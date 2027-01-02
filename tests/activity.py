#!/usr/bin/env python3
"""Activity counts are local, replay-safe, and never fall back to upstream reads."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import http.server
import io
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tauceti_worker import activity as a
from tauceti_worker import fleet_events


class ActivityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(
            os.environ,
            {
                "TAUCETI_ACTIVITY_DIR": self.tmp.name,
                "TAUCETI_FLEET_EVENTS": self.tmp.name + "/worker-events.jsonl",
                "TAUCETI_BUDGET_DIR": self.tmp.name + "/budget",
                "TAUCETI_ACTIVITY_CI_DB": self.tmp.name + "/ci-events.sqlite",
                "TAUCETI_FLEET_MACHINE_ID": "machine",
                "TAUCETI_WORKER_ID": "worker",
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(setattr, a, "_round", None)
        self.now = time.time()

    def test_collector_keeps_minute_cadence_without_overlapping_or_replaying_missed_ticks(self):
        from tauceti_worker import processes, worker_scopes

        clock = [0.0]
        starts, waits = [], []
        durations = iter([40, 82, 3, 1, 2])
        exits = iter([0, 0, 1, -signal.SIGTERM, -signal.SIGKILL])

        class Stop:
            def is_set(self):
                return len(waits) == 5

            def wait(self, delay):
                waits.append(delay)
                clock[0] += delay

        def refresh(argv, **kwargs):
            self.assertEqual(
                argv[-5:], ["activity", "refresh", "--json", "--config", str(Path(self.tmp.name) / "workers.toml")]
            )
            self.assertEqual(kwargs["env"]["TAUCETI_ACTIVITY_DIR"], self.tmp.name)
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
            self.assertTrue(kwargs["check"])
            starts.append(clock[0])
            clock[0] += next(durations)
            returncode = next(exits)
            if returncode:
                raise subprocess.CalledProcessError(returncode, argv)

        # Run the actual collector body synchronously with a controlled clock.
        # Thread creation is the only scheduling boundary replaced here.
        def start_thread(**kwargs):
            return SimpleNamespace(start=kwargs["target"])

        with (
            patch.object(a.threading, "Event", return_value=Stop()),
            patch.object(a.threading, "Thread", side_effect=start_thread),
            patch.object(a.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(processes, "run", side_effect=refresh),
            patch.object(a, "atomic_json", wraps=a.atomic_json) as publish,
            patch.object(worker_scopes, "collect_oom_events", return_value=False),
        ):
            a.start_collector(Path(self.tmp.name) / "workers.toml")
        self.assertEqual(starts, [0, 60, 142, 202, 262])
        self.assertEqual(waits, [20, 0, 57, 59, 58])
        self.assertEqual(publish.call_count, 2, "failed/OOM children report errors; intentional SIGTERM does not")
        self.assertEqual(a.read_json(a.root() / "preparation-error.json")["error"], "CalledProcessError")

    def test_live_sampling_continues_while_historical_refresh_is_blocked(self):
        from tauceti_worker import activity_live, processes, worker_scopes

        entered, release, sampled = threading.Event(), threading.Event(), threading.Event()

        def refresh(*args, **kwargs):
            entered.set()
            release.wait(5)

        with (
            patch.object(processes, "run", side_effect=refresh),
            patch.object(worker_scopes, "collect_oom_events", return_value=False),
            patch.object(activity_live, "sample", side_effect=sampled.set),
        ):
            stop = a.start_collector(None)
            try:
                self.assertTrue(entered.wait(2))
                self.assertTrue(sampled.wait(2), "live sampling must not wait for the historical subprocess")
            finally:
                stop.set()
                release.set()
                for thread in threading.enumerate():
                    if thread.name in {"activity-preparation", "live-spending"}:
                        thread.join(2)

    def test_collector_owner_exit_cleans_refresh_descendants_and_releases_locks(self):
        import fcntl

        from tauceti_worker.paths import self_env

        marker = a.root() / "child-started"
        locks = [a.root() / "prepare.lock", a.root() / "helper.lock"]
        helper = (
            "import fcntl,sys,time;from pathlib import Path;"
            "lock=open(sys.argv[1],'a');fcntl.flock(lock,fcntl.LOCK_EX);"
            "Path(sys.argv[2]).touch();time.sleep(60)"
        )
        refresh = (
            "import fcntl,subprocess,sys;"
            "lock=open(sys.argv[1],'a');fcntl.flock(lock,fcntl.LOCK_EX);"
            f"subprocess.run([sys.executable,'-c',{helper!r},sys.argv[2],sys.argv[3]],check=True)"
        )
        argv = [sys.executable, "-c", refresh, *map(str, locks), str(marker)]
        wait_for_child = f"while not Path({str(marker)!r}).exists(): time.sleep(.01)"
        owner_code = (
            "import os,time;from pathlib import Path;from tauceti_worker import activity,paths,worker_scopes;"
            f"paths.self_argv=lambda *args:{argv!r};"
            "worker_scopes.collect_oom_events=lambda *args:False;activity.start_collector(None);"
            f"exec({wait_for_child!r});os._exit(0)"
        )
        with subprocess.Popen(
            [sys.executable, "-c", owner_code],
            env=self_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
        ) as owner:
            try:
                owner.wait(timeout=15)
            except BaseException:
                owner.kill()
                raise
            self.assertEqual(owner.returncode, 0)
        self.assertTrue(marker.exists(), "refresh helper never acquired its lock")
        for path in locks:
            with path.open("a") as lock:
                deadline = time.monotonic() + 5
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            self.fail(f"orphaned refresh process still holds {path.name}")
                        time.sleep(0.01)

    def test_refresh_child_inherits_activity_root_and_respects_existing_preparation_lock(self):
        import fcntl

        from tauceti_worker.paths import self_argv, self_env

        published = dict(version=1, prepared_at=self.now, all={"marker": "previous publication"}, errors=[])
        a.atomic_json(a.root() / "summary.json", published)
        with (a.root() / "prepare.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            child = subprocess.run(
                self_argv("activity", "refresh", "--json", "--config", str(a.root() / "workers.toml")),
                env=self_env(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            )
        self.assertEqual(json.loads(child.stdout)["summary"], published["all"])
        self.assertEqual(a.read_json(a.root() / "summary.json"), published)
        self.assertFalse((a.root() / "activity.sqlite").exists())

    def finish(self, age, kind="review", outcome="completed", rid=None):
        rid = rid or str(age)
        with patch.object(a.time, "time", return_value=self.now - age):
            a.emit("round_finished", key=rid, round_id=rid, round_type=kind, outcome=outcome)

    def test_receipts_stay_durable_and_missing_derived_views_rebuild_from_ingested_facts(self):
        from tauceti_worker import runtime_status

        with patch.object(runtime_status.os, "fsync", wraps=os.fsync) as sync:
            self.assertTrue(
                a.emit("round_finished", round_id="durable-round", round_type="review", outcome="completed")
            )
            self.assertEqual(sync.call_count, 1)
        with patch("tauceti_worker.activity_live.atomic_json", wraps=a.atomic_json) as publish:
            a.prepare(now=time.time() + 1)
        views = [call for call in publish.call_args_list if call.args[0].name != "preparation-error.json"]
        self.assertTrue(views)
        self.assertTrue(all(call.kwargs.get("durable") is False for call in views), views)
        self.assertFalse(list((a.root() / "pending").glob("*.json")))
        for path in (a.root() / "summary.json", a.scope_path("workers", "worker"), a.scope_path("groups", "machine")):
            path.write_text("")  # Simulate a disposable cache lost during a power failure.
        self.assertFalse(a.cached()["available"])
        a.prepare(now=time.time() + 2)
        for selection in ({}, {"worker": "worker"}, {"group": "machine"}):
            restored = a.cached(**selection)
            self.assertTrue(restored["available"], restored)
            self.assertEqual(restored["summary"]["rounds"]["total"]["review"]["finished"], 1)

    def test_nondurable_view_still_replaces_atomically_and_cleans_failed_temp_file(self):
        from tauceti_worker import runtime_status

        path = a.root() / "view.json"
        a.atomic_json(path, {"old": True})
        with (
            patch.object(runtime_status.os, "fsync", side_effect=AssertionError("derived view forced to disk")),
            patch.object(runtime_status.os, "replace", side_effect=OSError("rename failed")),
            self.assertRaises(OSError),
        ):
            a.atomic_json(path, {"new": True}, durable=False)
        self.assertEqual(a.read_json(path), {"old": True})
        self.assertFalse(list(a.root().glob(".view.json.*")))

    def test_upgrade_preserves_usage_history_and_ignores_old_containment_projection(self):
        with contextlib.closing(a._connect()) as db, db:
            db.execute("CREATE TABLE containment(boundary TEXT PRIMARY KEY, cleanup TEXT)")
            db.execute("INSERT INTO containment VALUES ('historical', 'namespace-unconfirmed')")
            db.execute("INSERT INTO conversation_costs VALUES ('paid', 'worker', 'machine', 1, 2, '17.25')")
        a.emit("containment_result", boundary="old", cleanup="namespace-unconfirmed")
        with contextlib.closing(a._connect()) as db, db:
            a._consume(db, [])
            self.assertEqual(
                tuple(db.execute("SELECT * FROM containment").fetchone()), ("historical", "namespace-unconfirmed")
            )
            self.assertEqual(db.execute("SELECT cost FROM conversation_costs WHERE id='paid'").fetchone()[0], "17.25")

    def test_host_cache_metrics_are_in_prepared_group_status(self):
        from tauceti_worker import expanded_cache

        a.atomic_json(a.root() / "cleanup.json", dict(at=1, managed_bytes=1024, protected_bytes=512))
        a.emit("round_started", worker="one", group="host-one", round_id="round-one")
        with patch.object(expanded_cache, "summary", return_value=dict(workers=1, hits=10, expanded=2, seconds=3)):
            value = a.prepare()
        self.assertEqual(value["groups"]["host-one"]["storage_cleanup"]["managed_bytes"], 1024)
        self.assertEqual(a.cached(group="host-one")["summary"]["expanded_cache"]["hits"], 10)

    def test_table_aligns_all_rows_and_lists_zero_count_work_types(self):
        self.finish(10, kind="fix")
        a.prepare(now=self.now)
        value = a.cached()
        self.assertEqual(value["summary"]["round_types"], list(a.ROUND_TYPES))
        value["summary"]["rounds"]["total"]["fix"]["finished"] = 12345678
        with contextlib.redirect_stdout(io.StringIO()) as output:
            a.display(value)
        lines = output.getvalue().splitlines()
        header = next(line for line in lines if line.startswith("Finished rounds"))
        expected_ends = [header.index(h) + len(h) for h in ("1h", "3h", "24h", "7d", "All time")]
        data_rows = [line for line in lines if re.search(r"\d+\s+\d+\s+\d+\s+\d+$", line)]
        for line in data_rows:
            self.assertEqual([m.end() for m in re.finditer(r"\d+", line)], expected_ends, line)
        for kind in ("roadmap", "review", "fix-ci", "progress", "security-audit", "no-work"):
            line = next(line for line in data_rows if line.strip().startswith(kind + " "))
            self.assertEqual(re.findall(r"\d+", line), ["0"] * 5)
        self.assertNotIn("unrecorded", output.getvalue())
        self.assertNotIn("Older resource logs", output.getvalue())
        self.assertNotIn("totals cover", output.getvalue())
        self.assertNotIn("Outcome rows are subsets", output.getvalue())
        pr_start = next(i for i, line in enumerate(lines) if line.startswith("PRs authored"))
        self.assertEqual(lines[pr_start - 1], "")

    def test_mathlib_worker_message_states_survive_fleet_aggregation(self):
        a.prepare(now=self.now)
        one, two, older = a.cached(), a.cached(), a.cached()
        private_reason = "Mathlib dependency is not available for sharing"
        clear_reason = "sharing was skipped because the Mathlib checkout was absent."
        idle_reason = "shared view released; awaiting next natural round"
        one["summary"]["shared_mathlib"] = dict(
            private=2,
            idle=14,
            reasons=[private_reason, idle_reason],
            reasons_by_mode={"private": [private_reason], "idle": [idle_reason]},
        )
        two["summary"]["shared_mathlib"] = dict(
            private=1, reasons=[clear_reason], reasons_by_mode={"private": [clear_reason]}
        )
        older["summary"]["shared_mathlib"] = dict(private=1, reasons=["legacy reason"])
        for value in (one, a.activity_summary.combine([one, two, older])):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                a.display(value)
            self.assertEqual(output.getvalue().count(f"  Private builds: {clear_reason}\n"), 1)
            self.assertNotIn(idle_reason, output.getvalue())
            self.assertNotIn(f"  {private_reason}\n", output.getvalue())
        self.assertIn("  Worker message (state unavailable): legacy reason\n", output.getvalue())
        with contextlib.redirect_stdout(io.StringIO()) as output:
            a.display(older)
        self.assertIn("  Worker message (state unavailable): legacy reason\n", output.getvalue())
        older["summary"]["shared_mathlib"] = dict(idle=1, reasons=[idle_reason])
        with contextlib.redirect_stdout(io.StringIO()) as output:
            a.display(a.activity_summary.combine([older]))
        self.assertNotIn(idle_reason, output.getvalue())
        older["summary"]["shared_mathlib"] = dict(private=1, reasons=[private_reason, idle_reason])
        for value in (older, a.activity_summary.combine([older])):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                a.display(value)
            self.assertIn(f"  Private builds: {clear_reason}\n", output.getvalue())
            self.assertNotIn(idle_reason, output.getvalue())
        older["summary"]["shared_mathlib"] = dict(blocked=1, reasons=[private_reason])
        with contextlib.redirect_stdout(io.StringIO()) as output:
            a.display(older)
        self.assertIn(
            "  Blocked builds: the Mathlib checkout was absent, but sharing is required.\n", output.getvalue()
        )
        older["summary"]["shared_mathlib"]["private"] = 1
        with contextlib.redirect_stdout(io.StringIO()) as output:
            a.display(older)
        self.assertIn(f"  Worker message (state unavailable): {private_reason}\n", output.getvalue())

    def test_current_work_counts_distinct_workers_not_unfinished_receipts(self):
        a.prepare(now=self.now)
        with contextlib.closing(a._connect()) as db, db:
            for key, worker in (("one", "w1"), ("duplicate", "w1"), ("two", "w2")):
                db.execute(
                    "INSERT INTO rounds(id,worker,scope,kind,started) VALUES (?,?,?,'fix',?)",
                    (key, worker, "machine", self.now - 5),
                )
            summary = a._summary(db, self.now, "scope", "machine")
        self.assertEqual(summary["running"], 2)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            a.display(dict(available=True, summary=summary))
        self.assertIn("Currently: 2 workers working;", output.getvalue())

    def test_windows_total_failures_and_idempotent_replays(self):
        for age in (10, 3600, 3601, 10800, 10801, 86400, 86401, 604800, 604801):
            self.finish(age)
        self.finish(10)  # Same receipt, not an additional round.
        self.finish(20, kind="fix", outcome="timeout")
        a.prepare(now=self.now)
        s = a.cached(group="machine")["summary"]
        self.assertEqual([s["rounds"][w]["review"]["finished"] for w in a.WINDOWS], [2, 4, 6, 8, 9])
        self.assertEqual(s["rounds"]["3h"]["fix"]["failed"], 1)
        a.prepare(now=self.now)
        self.assertEqual(a.cached()["summary"]["rounds"], s["rounds"])

    def test_own_pr_closure_is_a_finished_round_and_not_a_failure(self):
        self.finish(10, kind="rebase", outcome="closed-by-agent")
        self.finish(20, kind="rebase", outcome="failed")
        a.prepare(now=self.now)
        s = a.cached(group="machine")["summary"]
        self.assertEqual(s["rounds"]["1h"]["rebase"], dict(finished=2, failed=1, unknown=0, closed=1))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            a.display(a.cached(group="machine"))
        self.assertRegex(output.getvalue(), r"\n    failed/timed out +1 ")
        self.assertRegex(output.getvalue(), r"\n    closed own PR +1 ")

    def test_round_lifecycle_selection_no_work_waits_and_interruption(self):
        r = a.Round("worker")
        r.select("roadmap")
        r.finish()
        r.finish()
        r = a.Round("worker")
        r.rc = 76
        r.finish()
        for code in (80, 81):
            r = a.Round("worker")
            r.rc = code
            r.finish()
        from tauceti_worker.config import ClaimCollision

        r = a.Round("worker")
        r.finish(ClaimCollision("peer owns this PR"))
        r = a.Round("worker")
        r.finish()
        a.emit("round_started", round_id="killed", pid=999999999, hostname=__import__("socket").gethostname())
        a.prepare(now=time.time())
        s = a.cached(worker="worker")["summary"]
        self.assertEqual(s["rounds"]["total"]["roadmap"]["finished"], 1)
        self.assertEqual(s["rounds"]["total"]["no-work"]["finished"], 1)
        self.assertEqual(s["interrupted_unfinished"], 1)
        self.assertEqual(s["running"], 0)

    def test_a_target_list_with_no_eligible_item_has_its_own_outcome(self):
        from tauceti_worker.config import NoEligibleTarget, NoProgress, SourceUnavailable, TargetsPassedOver

        rounds = {}
        for name, exc in (
            ("none", NoEligibleTarget("the target list offers nothing to author")),
            ("plain", NoProgress("cannot read pull requests for the target list")),
            ("passed", TargetsPassedOver("none of the 8 eligible target(s) tried this round can be taken")),
            ("read", SourceUnavailable("open pull requests are unavailable")),
        ):
            r = a.Round("worker")
            r.select("roadmap")
            r.finish(exc)
            rounds[name] = r.id
        with contextlib.closing(a._connect()) as db, db:
            a._consume(db, [])
            outcome = {
                name: db.execute("SELECT outcome FROM rounds WHERE id=?", (rid,)).fetchone()[0]
                for name, rid in rounds.items()
            }
        self.assertEqual(
            outcome, {"none": "no-eligible-target", "plain": "no-progress", "passed": "no-progress", "read": "failed"}
        )

    def test_a_pre_agent_preparation_timeout_is_no_progress(self):
        # tauchonki, 15 Dec: shared Mathlib's `lake env lean --version` timed out before any agent
        # started. Other preparation outages (a refused view, a broken checkout) stay failures.
        from tauceti_worker.agents import BuildCacheUnavailable
        from tauceti_worker.round_storage import SharedViewMismatch

        rounds = {}
        for name, exc in (
            (
                "timeout",
                BuildCacheUnavailable(
                    "shared Mathlib preparation unavailable: Command ['lake', 'env', 'lean', '--version']"
                    " timed out after 120 seconds",
                    timed_out=True,
                ),
            ),
            ("refused", BuildCacheUnavailable("shared Mathlib preparation unavailable: Lean toolchain is unavailable")),
            ("view", SharedViewMismatch("shared Mathlib view changed")),
            ("crash", RuntimeError("agent session crashed")),
            ("unrelated", type("Unrelated", (Exception,), {"timed_out": True})("an unrelated timeout")),
        ):
            r = a.Round("worker")
            r.select("fix")
            r.finish(exc)
            rounds[name] = r.id
        with contextlib.closing(a._connect()) as db, db:
            a._consume(db, [])
            outcome = {
                name: db.execute("SELECT outcome FROM rounds WHERE id=?", (rid,)).fetchone()[0]
                for name, rid in rounds.items()
            }
        self.assertEqual(
            outcome,
            {"timeout": "no-progress", "refused": "failed", "view": "failed", "crash": "failed", "unrelated": "failed"},
        )

    def test_round_metrics_record_phases_from_every_process_and_resources_in_either_order(self):
        from tauceti_worker import round_phases
        from tauceti_worker.config import ClaimCollision

        r = a.Round("worker")
        journal = os.environ[round_phases.ENV]
        r.select("fix")
        round_phases.record("cache_preparation", 240.5)
        round_phases.record("agent", 1800)
        # A child process of the round (an agent's `gh` against Forgejo) writes to the same journal.
        child = (
            "import sys; sys.path.insert(0, sys.argv[1]); from tauceti_worker import round_phases as p;"
            " p.record('forgejo', 12.25); p.record('forgejo', 0.75); p.record('unknown', 9)"
        )
        subprocess.run([sys.executable, "-c", child, str(Path(__file__).resolve().parent.parent)], check=True)
        with round_phases.timed("verify"):
            pass
        # The resource sampler finishes after the round, so its receipt may be ingested first.
        a.emit(
            "resource_report",
            key=r.id + ":resources",
            round_id=r.id,
            wall_seconds=2400.0,
            cpu_seconds=900.5,
            max_rss_bytes=2**30,
        )
        with contextlib.closing(a._connect()) as db, db:
            a._consume(db, [])
        r.finish()
        self.assertNotIn(round_phases.ENV, os.environ)
        self.assertFalse(Path(journal).exists())
        waited = a.Round("worker")
        waited.select("review")
        waited.finish(ClaimCollision("peer owns this PR"))
        with contextlib.closing(a._connect()) as db, db:
            a._consume(db, [])
            row = dict(db.execute("SELECT * FROM round_metrics WHERE round_id=?", (r.id,)).fetchone())
            wait = dict(db.execute("SELECT * FROM round_metrics WHERE round_id=?", (waited.id,)).fetchone())
        self.assertEqual((row["cpu"], row["max_rss"]), (900.5, 2**30))
        self.assertEqual(
            (row["cache_preparation"], row["agent"], row["forgejo"], row["review"], row["github"]),
            (240.5, 1800.0, 13.0, None, None),
        )
        self.assertGreaterEqual(row["verify"], 0)
        self.assertLess(row["wall"], 60)  # The round's own clock wins over the sampler's.
        self.assertIsNotNone(row["selection"])
        self.assertEqual(
            json.loads(row["phase_counts"]), {"agent": 1, "cache_preparation": 1, "forgejo": 2, "verify": 1}
        )
        self.assertEqual((wait["cpu"], wait["selection"] is not None), (None, True))
        with contextlib.closing(a._connect()) as db:
            outcomes = dict(
                db.execute(
                    "SELECT m.round_id, r.kind || ':' || r.outcome FROM round_metrics m JOIN rounds r ON r.id=m.round_id"
                )
            )
        self.assertEqual(outcomes, {r.id: "fix:completed", waited.id: "review:waiting"})
        # Phase receipts are not round lifecycle receipts.
        with contextlib.closing(a._connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM rounds").fetchone()[0], 2)

    def test_round_phase_recording_never_raises(self):
        from tauceti_worker import round_phases

        with patch.dict(os.environ, {round_phases.ENV: self.tmp.name + "/missing/dir/round.jsonl"}):
            round_phases.record("agent", 5)
            with round_phases.timed("agent"):
                pass
        self.assertEqual(round_phases.collect(Path(self.tmp.name) / "absent.jsonl"), dict(seconds={}, counts={}))
        # A fresh activity root stays private when the round creates it for its journal.
        with patch.dict(os.environ, {"TAUCETI_ACTIVITY_DIR": self.tmp.name + "/fresh/activity"}):
            a.Round("worker").finish()
            self.assertEqual(Path(self.tmp.name + "/fresh/activity").stat().st_mode & 0o777, 0o700)
        # A killed round never collects its journal; preparation removes it once it is days old.
        stale, live = a.root() / "phases" / "killed.jsonl", a.root() / "phases" / "running.jsonl"
        stale.parent.mkdir(parents=True, exist_ok=True)
        for path in (stale, live):
            round_phases.record("agent", 1, path)
        os.utime(stale, (time.time() - 3 * 86400,) * 2)
        with contextlib.closing(a._connect()) as db, db:
            a._consume(db, [])
        self.assertEqual((stale.exists(), live.exists()), (False, True))

    def test_live_round_kind_follows_its_latest_selection(self):
        def kind(rid):
            with contextlib.closing(a._connect()) as db, db:
                a._consume(db, [])
                return db.execute("SELECT kind FROM rounds WHERE id=?", (rid,)).fetchone()[0]

        r = a.Round("worker")
        r.select("review")
        self.assertEqual(kind(r.id), "review")
        pending = a.root() / "pending"
        # Later selections apply in sequence order, not receipt arrival or clock order,
        # including an older selection that reaches a later collector run.
        with patch.object(a.time, "time", return_value=self.now - 60):
            r.select("roadmap")
        held = {path: path.read_bytes() for path in pending.glob("*.json")}
        for path in held:
            path.unlink()
        r.select("fix")
        self.assertEqual(kind(r.id), "fix")
        for path, body in held.items():
            path.write_bytes(body)
        self.assertEqual(kind(r.id), "fix")
        r.finish()
        self.assertEqual(kind(r.id), "fix")
        # A selection receipt replayed after the finish cannot relabel the finished round.
        a.emit("round_selected", round_id=r.id, worker="worker", round_type="review", selection=99)
        self.assertEqual(kind(r.id), "fix")
        with contextlib.closing(a._connect()) as db, db:
            self.assertIsNone(db.execute("SELECT 1 FROM round_selections WHERE round_id=?", (r.id,)).fetchone())

    def test_deferred_creation_keeps_origin_and_reconciles_without_moving_finish(self):
        from tauceti_worker import github_outbox as outbox

        r = a.Round("worker")
        r.select("roadmap")
        original = r.id
        with patch.dict(os.environ, {"TAUCETI_GITHUB_SHARED_DIR": self.tmp.name + "/shared", "GH_TOKEN": "fixture"}):
            env = dict(os.environ)
            argv = ["gh", "pr", "create", "--repo", "org/repo", "--head", "author:branch", "--body", "proof"]
            path = outbox.prepare(argv, env, self.tmp.name)
            outbox.finish(path, subprocess.CompletedProcess(argv, 1, "", "rate limit exceeded"), before_request=True)
            a.observation("unconfirmed")
            r.finish()
            # Preparation counts only what happened by its `now`. Rounds and receipts record the real
            # clock, which a loaded runner can carry seconds past setUp's, so a preparation that must
            # see them is timed from the clock rather than from self.now (as below and elsewhere).
            prepared = time.time() + 1
            a.prepare(now=prepared)
            with contextlib.closing(a._connect()) as db:
                before = dict(db.execute("SELECT * FROM rounds WHERE id=?", (original,)).fetchone())
                self.assertEqual(before["outcome"], "unconfirmed")
            # The retry runs in a different round, with a different current host
            # identity. The retained intent owns attribution, not the drainer.
            with (
                patch.dict(
                    os.environ, {"TAUCETI_ACTIVITY_ROUND_ID": "later-round", "TAUCETI_FLEET_MACHINE_ID": "later-host"}
                ),
                patch.object(
                    outbox.tr,
                    "execute",
                    return_value=subprocess.CompletedProcess(argv, 0, "https://github.com/org/repo/pull/7", ""),
                ),
            ):
                self.assertEqual(outbox.drain(env), [])
        a.prepare(now=max(prepared + 1, time.time() + 1))
        with contextlib.closing(a._connect()) as db:
            after = dict(db.execute("SELECT * FROM rounds WHERE id=?", (original,)).fetchone())
            self.assertEqual(after, {**before, "outcome": "completed"})
            self.assertIsNone(db.execute("SELECT * FROM rounds WHERE id='later-round'").fetchone())
            self.assertEqual(
                tuple(db.execute("SELECT worker,scope FROM prs WHERE number=7").fetchone()), ("worker", "machine")
            )
        self.assertEqual(a.cached()["summary"]["rounds"]["total"]["roadmap"], dict(finished=1, failed=0, unknown=0))

    def test_publication_evidence_is_order_independent_and_conservative(self):
        import itertools

        base = dict(version=1, worker="worker", group="machine")
        for n, order in enumerate(itertools.permutations(("start", "finish", "publication"))):
            rid = f"ordering-{n}"
            receipts = dict(
                start=dict(kind="round_started", at=self.now - 20),
                finish=dict(kind="round_finished", round_type="roadmap", outcome="unconfirmed", at=self.now - 10),
                publication=dict(kind="pr_created", repository="org/repo", pr=n + 10, at=self.now),
            )
            with contextlib.closing(a._connect()) as db, db:
                for key in (*order, *order):  # Both delivery order and duplicate replay.
                    a._ingest(db, {**base, **receipts[key], "id": rid + key, "round_id": rid})
                row = db.execute("SELECT outcome,finished FROM rounds WHERE id=?", (rid,)).fetchone()
                self.assertEqual(tuple(row), ("completed", self.now - 10))
        cases = (
            ("unconfirmed", "roadmap", "worker", "machine", "pr_created", {}, "completed"),
            ("unknown", "fix", "worker", "machine", "pr_activity", dict(activity="branch_push"), "completed"),
            ("unconfirmed", "fix", "worker", "machine", "pr_activity", dict(publication="closure"), "completed"),
            ("unconfirmed", "fix", "worker", "machine", "pr_activity", dict(publication="reply"), "unconfirmed"),
            ("unconfirmed", "fix", "worker", "machine", "pr_created", {}, "unconfirmed"),
            ("unconfirmed", "roadmap", "peer", "machine", "pr_created", {}, "unconfirmed"),
            ("unconfirmed", "roadmap", "worker", "other", "pr_created", {}, "unconfirmed"),
            ("failed", "roadmap", "worker", "machine", "pr_created", {}, "failed"),
            ("timeout", "roadmap", "worker", "machine", "pr_created", {}, "timeout"),
            ("no-progress", "roadmap", "worker", "machine", "pr_created", {}, "no-progress"),
        )
        with contextlib.closing(a._connect()) as db, db:
            for n, (outcome, phase, worker, scope, kind, fields, expected) in enumerate(cases):
                rid = f"conservative-{n}"
                a._ingest(
                    db,
                    {
                        **base,
                        "id": rid,
                        "round_id": rid,
                        "kind": "round_finished",
                        "round_type": phase,
                        "outcome": outcome,
                        "at": self.now - 10,
                    },
                )
                a._ingest(
                    db,
                    {
                        **base,
                        "id": rid + "pub",
                        "round_id": rid,
                        "kind": kind,
                        "repository": "org/repo",
                        "pr": n + 100,
                        "worker": worker,
                        "group": scope,
                        "at": self.now,
                        **fields,
                    },
                )
                self.assertEqual(db.execute("SELECT outcome FROM rounds WHERE id=?", (rid,)).fetchone()[0], expected)
            # A process that never emitted a finish still has no trusted finish time.
            a._ingest(
                db, {**base, "id": "unfinished", "round_id": "unfinished", "kind": "round_started", "at": self.now - 10}
            )
            a._ingest(
                db,
                {
                    **base,
                    "id": "unfinished-pub",
                    "round_id": "unfinished",
                    "kind": "pr_created",
                    "repository": "org/repo",
                    "pr": 200,
                    "at": self.now,
                },
            )
            self.assertEqual(
                tuple(db.execute("SELECT finished,outcome FROM rounds WHERE id='unfinished'").fetchone()), (None, None)
            )

    def test_lost_creation_acknowledgement_reconciles_original_round(self):
        from tauceti_worker import github_outbox as outbox

        with patch.dict(os.environ, {"TAUCETI_GITHUB_SHARED_DIR": self.tmp.name + "/shared", "GH_TOKEN": "fixture"}):
            r = a.Round("worker")
            r.select("roadmap")
            env = dict(os.environ)
            argv = ["gh", "pr", "create", "--repo", "org/repo", "--head", "author:branch", "--body", "proof"]
            path = outbox.prepare(argv, env, self.tmp.name)
            outbox.finish(path, subprocess.CompletedProcess(argv, 1, "", "lost response"))
            a.observation("unconfirmed")
            r.finish()
            data = {
                "data": {
                    "repository": {
                        "pullRequests": {
                            "nodes": [
                                {
                                    "url": "https://github.com/org/repo/pull/7",
                                    "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                    "headRepositoryOwner": {"login": "author"},
                                }
                            ],
                            "pageInfo": {"hasNextPage": False},
                        }
                    }
                }
            }
            with patch.object(
                outbox.tr, "execute", return_value=subprocess.CompletedProcess([], 0, json.dumps(data), "")
            ) as read:
                self.assertEqual(outbox.drain(env), [])
                self.assertEqual(read.call_count, 1)
                self.assertEqual(read.call_args.args[0][:3], ["gh", "api", "graphql"])
        a.prepare(now=time.time() + 1)
        self.assertEqual(a.cached()["summary"]["rounds"]["total"]["roadmap"], dict(finished=1, failed=0, unknown=0))

    def test_legacy_publication_does_not_borrow_the_draining_round(self):
        with patch.dict(os.environ, {"TAUCETI_ACTIVITY_ROUND_ID": "unrelated"}):
            fleet_events.mutation(
                {"argv": ["pr", "create"]}, SimpleNamespace(stdout="https://github.com/org/repo/pull/7")
            )
        receipts = [json.loads(p.read_text()) for p in (a.root() / "pending").glob("*.json")]
        self.assertEqual(len(receipts), 1)
        self.assertNotIn("round_id", receipts[0])

    def test_closing_an_already_closed_pr_is_not_a_closure(self):
        close = {"argv": ["pr", "close", "7", "--repo", "org/repo"]}
        fleet_events.mutation(close, SimpleNamespace(stdout="", stderr="! Pull request org/repo#7 is already closed"))
        fleet_events.mutation(close, SimpleNamespace(stdout="", stderr="✓ Closed pull request org/repo#7"))
        receipts = [json.loads(p.read_text()) for p in (a.root() / "pending").glob("*.json")]
        self.assertEqual(sorted(str(r.get("publication")) for r in receipts), ["None", "closure"])

    def test_pr_creation_is_recorded_without_fleet_journal(self):
        with patch.dict(os.environ, {"TAUCETI_FLEET_EVENTS": ""}):
            fleet_events.mutation(
                {"argv": ["pr", "create"]}, SimpleNamespace(stdout="https://github.com/org/repo/pull/7")
            )
        with patch.object(a, "observe", side_effect=AssertionError("No configured endpoint")):
            a.prepare(now=time.time() + 1)
        s = a.cached()["summary"]
        self.assertEqual(s["pr_windows"]["total"]["authored"], 1)
        self.assertEqual(s["unknown_prs"], 1)

    def test_forgejo_prs_count_by_forge_and_never_collide_with_github_numbers(self):
        from tauceti_worker import activity_forgejo

        machine = "11e2756f00000000"
        config = Path(self.tmp.name) / "workers.toml"
        config.write_text('version = 1\n[[workers]]\nid = "w"\nforgejo = true\nnew_pr_forge = "forgejo"\n')

        def iso(at):
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))

        bors = activity_forgejo.BORS_MERGED_PREFIX
        issues = [
            dict(number=5, state="open", title="feat: a", closed_at=None, pull_request=dict(merged=False)),
            dict(
                number=6,
                state="closed",
                title=bors + "feat: b",
                closed_at=iso(self.now - 1800),
                pull_request=dict(merged=False),
            ),
            dict(number=7, state="open", title="feat: c", closed_at=None, pull_request=dict(merged=False)),
        ]
        branches = {5: "roadmap/a-fleet-11e2756f-3", 6: "roadmap/b-fleet-11e2756f-4", 7: "roadmap/c-fleet-1752e85b-1"}
        requests = []

        def get(repo, path, timeout=10):
            requests.append(path)
            if path.startswith("/issues"):
                return issues if "page=1" in path else []
            number = int(path.rsplit("/", 1)[1])
            # A landed PR's branch is gone; only its label keeps the name.
            head = dict(label=branches[number], ref=f"refs/pull/{number}/head", sha="")
            return dict(number=number, created_at=iso(self.now - 3600 * number), head=head)

        with patch.dict(os.environ, {"TAUCETI_FLEET_MACHINE_ID": machine}):
            fleet_events.mutation(  # GitHub PR #5 is a different PR from Forgejo #5.
                {"argv": ["pr", "create"]}, SimpleNamespace(stdout="https://github.com/TauCetiProject/TauCeti/pull/5")
            )
            with (
                patch.object(activity_forgejo, "_get", side_effect=get),
                patch.object(a, "observe", return_value=None),
                patch.object(activity_forgejo, "measure"),  # Landed PRs' measurements are tested separately.
            ):
                a.prepare(config, now=self.now + 1)
                self.assertEqual(sum(p.startswith("/pulls/") for p in requests), 3)
                s = a.cached(group=machine)["summary"]
                self.assertEqual(s["pr_windows"]["24h"]["authored"], 3)
                self.assertEqual(s["pr_windows"]["24h"]["authored_forgejo"], 2)
                self.assertEqual(s["pr_windows"]["24h"]["landed"], 1)
                self.assertEqual(s["pr_windows"]["24h"]["landed_forgejo"], 1)
                self.assertEqual(s["open_prs"], 1)  # Forgejo #5; GitHub #5 is not yet observed.
                # The next pass lists only updates since this one and fetches no PR again.
                requests.clear()
                a.prepare(config, now=self.now + 1 + activity_forgejo.INTERVAL)
                self.assertEqual([p for p in requests if p.startswith("/pulls/")], [])
                self.assertIn("since=", requests[0])

    def test_an_interrupted_forgejo_backfill_resumes_at_its_page(self):
        from tauceti_worker import activity_forgejo

        machine = "11e2756f00000000"
        config = Path(self.tmp.name) / "workers.toml"
        config.write_text('version = 1\n[[workers]]\nid = "w"\nforgejo = true\nnew_pr_forge = "forgejo"\n')
        pages = {
            p: [
                dict(number=10 * p + i, state="open", title="t", closed_at=None, pull_request=dict(merged=False))
                for i in range(2)
            ]
            for p in (1, 2, 3, 4)
        }
        requests, failing = [], {3}

        def get(repo, path, timeout=10):
            requests.append(path)
            if path.startswith("/issues"):
                page = int(path.rsplit("page=", 1)[1].split("&")[0])
                if page in failing:
                    failing.discard(page)
                    raise OSError("slow page")
                return pages.get(page, [])
            number = int(path.rsplit("/", 1)[1])
            return dict(
                number=number, created_at="2026-12-01T00:00:00Z", head=dict(label=f"x-{number}", ref="r", sha="")
            )

        with (
            patch.dict(os.environ, {"TAUCETI_FLEET_MACHINE_ID": machine}),
            patch.object(activity_forgejo, "_get", side_effect=get),
            patch.object(a, "observe", return_value=None),
            patch.object(activity_forgejo, "measure"),
        ):
            a.prepare(config, now=self.now + 1)
            listed = [p for p in requests if p.startswith("/issues")]
            self.assertEqual(len(listed), 3)  # pages 1 and 2, then page 3 fails
            # A failure on the overlap page (2) does not move the checkpoint back from page 3.
            requests.clear()
            failing.add(2)
            a.prepare(config, now=self.now + 2)
            self.assertEqual([p for p in requests if p.startswith("/issues")][-1][-6:], "page=2")
            requests.clear()
            a.prepare(config, now=self.now + 2)
            listed = [p for p in requests if p.startswith("/issues")]
            # Resumed one page before the failed page, not restarted at page 1.
            self.assertTrue(listed[0].endswith("page=2"), listed)
            self.assertFalse(any(p.endswith("page=1") for p in listed))
            requests.clear()
            a.prepare(config, now=self.now + 3 + activity_forgejo.INTERVAL)
            listed = [p for p in requests if p.startswith("/issues")]
            # The backfill completed; incremental passes start from when it began.
            since = datetime.fromtimestamp(self.now + 1 - activity_forgejo.SLACK, UTC).isoformat()
            self.assertIn(urllib.parse.urlencode({"since": since}), listed[0])

    @contextlib.contextmanager
    def forgejo(self, pages, pulls=None):
        """A fake Forgejo for activity_forgejo.refresh: `pages` lists PR numbers, `pulls` overrides PRs."""
        from tauceti_worker import activity_forgejo

        pulls = {} if pulls is None else pulls
        fake = SimpleNamespace(requests=[], errors=[], clock=0.0, cost=0.0, key="forgejo:x", module=activity_forgejo)

        def get(repo, path, timeout=10):
            fake.requests.append(path)
            if fake.cost > timeout:
                fake.clock += timeout
                raise TimeoutError
            fake.clock += fake.cost
            if path.startswith("/issues?"):
                page = int(urllib.parse.parse_qs(path.split("?")[1])["page"][0])
                rows = pages[page - 1] if page <= len(pages) else []
                if isinstance(rows, Exception):
                    raise rows
                if not isinstance(rows, list):
                    return rows
                return [
                    n
                    if isinstance(n, dict)
                    else dict(number=n, state="open", title="t", closed_at=None, pull_request=dict(merged=False))
                    for n in rows
                ]
            number = int(path.rsplit("/", 1)[1])
            pull = pulls.get(number, {})
            if isinstance(pull, Exception):
                raise pull
            head = dict(label=f"roadmap/x-fleet-11e2756f-{number}", ref="r", sha="s")
            return dict(
                dict(
                    number=number, state="open", title="t", merged=False, created_at="2026-12-01T00:00:00Z", head=head
                ),
                **pull,
            )

        def refresh(at):
            fake.requests.clear()
            fake.errors.clear()
            activity_forgejo.refresh(fake.db, "11e2756f00000000", self.now + at, fake.errors, {})
            return [p for p in fake.requests if p.startswith("/issues")]

        def rows(sql):
            return [tuple(row) for row in fake.db.execute(sql)]

        fake.refresh, fake.rows = refresh, rows
        fake.state = lambda: json.loads(rows(f"SELECT value FROM meta WHERE key='forgejo_prs:{fake.key}'")[0][0])
        with (
            contextlib.closing(a._connect()) as fake.db,
            patch.object(
                activity_forgejo, "repository", side_effect=lambda env: SimpleNamespace(key=fake.key, name="x/x")
            ),
            patch.object(activity_forgejo, "_get", side_effect=get),
            patch.object(activity_forgejo.time, "monotonic", side_effect=lambda: fake.clock),
        ):
            yield fake

    def test_a_trickling_forgejo_listing_keeps_the_unfinished_checkpoint(self):
        from tauceti_worker import activity_forgejo

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                try:
                    for byte in b"[" + b" " * 60 + b"]":
                        self.wfile.write(bytes([byte]))
                        time.sleep(0.05)  # shorter than the socket timeout, longer in total
                except OSError:
                    pass  # the client stopped reading

            def log_message(self, *args):
                pass

        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server, contextlib.ExitStack() as stack:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            stack.callback(server.shutdown)
            env = {"TAUCETI_FORGEJO_ORIGIN": f"http://127.0.0.1:{server.server_port}"}
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            errors = []
            with (
                contextlib.closing(a._connect()) as db,
                patch.object(activity_forgejo, "DEADLINE", 1),
                patch.object(urllib.request, "urlopen", opener.open),
            ):
                started = time.monotonic()
                activity_forgejo.refresh(db, "machine", self.now, errors, env)
                self.assertLess(time.monotonic() - started, 2.5)
                state = activity_forgejo._checkpoint(db, activity_forgejo.repository(env).key)
                self.assertEqual(errors, [])
                self.assertEqual(state["pass"]["page"], 1)
                self.assertNotIn("through", state)
                with patch.object(activity_forgejo, "_get", return_value=[]) as resumed:
                    activity_forgejo.refresh(db, "machine", self.now + 1, errors, env)
                resumed.assert_called_once()
                state = activity_forgejo._checkpoint(db, activity_forgejo.repository(env).key)
                self.assertNotIn("pass", state)
                self.assertEqual(state["through"], self.now)

    def test_forgejo_proxy_connect_and_tls_share_the_pass_deadline(self):
        from tauceti_worker import activity_forgejo

        handshake = threading.Event()
        release = threading.Event()

        class Proxy(http.server.BaseHTTPRequestHandler):
            def do_CONNECT(self):
                time.sleep(0.7)
                self.send_response_only(200, "Connection established")
                self.end_headers()
                self.connection.settimeout(2)
                if self.rfile.read(1) == b"\x16":  # TLS handshake record
                    handshake.set()
                    release.wait(3)  # never answer the ClientHello

            def log_message(self, *args):
                pass

        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Proxy) as server, contextlib.ExitStack() as stack:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            stack.callback(server.shutdown)
            stack.callback(release.set)
            proxy = f"http://127.0.0.1:{server.server_port}"
            env = {"TAUCETI_FORGEJO_ORIGIN": "https://forgejo.invalid"}
            with (
                contextlib.closing(a._connect()) as db,
                patch.dict(os.environ, {"https_proxy": proxy, "no_proxy": "localhost"}),
                patch.object(urllib.request, "_opener", None),  # discover the proxy from the environment
                patch.object(activity_forgejo, "DEADLINE", 1.2),
            ):
                errors = []
                started = time.monotonic()
                activity_forgejo.refresh(db, "machine", self.now, errors, env)
                elapsed = time.monotonic() - started
                self.assertTrue(handshake.is_set())
                self.assertLess(elapsed, 1.6)  # reusing the pre-CONNECT timeout takes about 1.9s
                self.assertEqual(errors, [])
                state = activity_forgejo._checkpoint(db, activity_forgejo.repository(env).key)
                self.assertEqual(state["pass"]["page"], 1)
                self.assertNotIn("through", state)

    def test_slow_forgejo_overlap_and_end_page_can_use_separate_budgets(self):
        pages = [[1]]
        with self.forgejo(pages) as fake:
            get = fake.module._get

            def slow(repo, path, timeout):
                if path.startswith("/issues?"):
                    fake.clock += 16  # each page fits alone, but not together
                return get(repo, path, timeout)

            with patch.object(fake.module, "_get", side_effect=slow):
                fake.refresh(0)
                fake.refresh(1)
                fake.refresh(2)
                self.assertNotIn("through", fake.state())
                pages[0] = [1, 2]  # the delayed overlap still has to be processed
                fake.refresh(3)
                self.assertEqual(fake.state()["through"], self.now)
                self.assertEqual(fake.rows("SELECT number FROM prs ORDER BY number"), [(1,), (2,)])

    def test_forgejo_direct_page_is_rechecked_after_a_deletion_during_overlap(self):
        pages = [[1], [2], [3]]
        with self.forgejo(pages) as fake:
            get = fake.module._get

            def slow(repo, path, timeout):
                if path.startswith("/issues?"):
                    fake.clock += 16
                return get(repo, path, timeout)

            with patch.object(fake.module, "_get", side_effect=slow):
                for at in range(3):
                    fake.refresh(at)
                self.assertEqual(fake.state()["pass"]["verify"], 1)
                pages[:] = [[2], [3]]
                for at in range(3, 6):
                    fake.refresh(at)
                self.assertEqual(fake.state()["through"], self.now)
                self.assertEqual(fake.rows("SELECT number FROM prs ORDER BY number"), [(1,), (2,), (3,)])

    def test_forgejo_full_overlap_can_push_a_row_back_into_an_empty_page(self):
        pages = [list(range(1, 51)), list(range(51, 101)), [101]]
        with self.forgejo(pages) as fake:
            get = fake.module._get

            def slow(repo, path, timeout):
                if path.startswith("/issues?"):
                    fake.clock += 16
                return get(repo, path, timeout)

            with patch.object(fake.module, "_get", side_effect=slow):
                for at in range(3):
                    fake.refresh(at)
                pages[:] = [list(range(2, 52)), list(range(52, 102))]
                fake.refresh(3)
                fake.refresh(4)
                pages[:] = [[102, *range(2, 51)], list(range(51, 101)), [101]]
                fake.refresh(5)
                pages[:] = [[102, *range(3, 52)], list(range(52, 102))]
                for at in range(6, 12):
                    fake.refresh(at)
                self.assertEqual(fake.state()["through"], self.now)
                self.assertEqual(fake.rows("SELECT number FROM prs WHERE number=101"), [(101,)])

    def test_a_trickling_forgejo_detail_does_not_block_the_next_pr(self):
        with self.forgejo([[1, 2]]) as fake:
            get = fake.module._get

            def slow(repo, path, timeout):
                if path == "/pulls/1":
                    fake.clock += fake.module.DEADLINE
                    raise TimeoutError
                return get(repo, path, timeout)

            with patch.object(fake.module, "_get", side_effect=slow):
                fake.refresh(0)
                self.assertEqual(fake.state()["pass"]["page"], 1)
                self.assertEqual(fake.rows("SELECT number FROM forgejo_retries"), [(1,)])
                fake.refresh(1)
                self.assertEqual(fake.rows("SELECT number FROM prs"), [(2,)])
                self.assertEqual(fake.state()["through"], self.now)

    def test_a_forgejo_detail_repeatedly_cut_short_gets_a_separate_retry(self):
        with self.forgejo([[1, 2]]) as fake, patch.object(fake.module, "DEADLINE", 8):
            get = fake.module._get

            def slow(repo, path, timeout):
                if path == "/pulls/1":
                    fake.clock += timeout
                    raise TimeoutError
                return get(repo, path, timeout)

            with patch.object(fake.module, "_get", side_effect=slow):
                fake.refresh(0)
                self.assertEqual(fake.rows("SELECT number FROM forgejo_retries"), [])
                fake.refresh(1)
                self.assertEqual(fake.rows("SELECT number FROM forgejo_retries"), [(1,)])
                fake.refresh(2)
                self.assertEqual(fake.rows("SELECT number FROM prs"), [(2,)])

    def test_an_incremental_forgejo_pass_out_of_time_resumes_in_the_same_window(self):
        pages = [[1]]
        with self.forgejo(pages) as fake:
            fake.refresh(0)
            pages[:] = [[n] for n in range(10, 20)]
            fake.cost = 4  # DEADLINE cuts the pass, listing reads included
            at = 1 + fake.module.INTERVAL
            first = fake.refresh(at)
            self.assertLess(len(first), 10)
            self.assertLessEqual(fake.clock, fake.module.DEADLINE)
            reached = fake.state()["pass"]["page"]
            self.assertGreater(reached, 1)
            passes = 1
            while "pass" in fake.state():  # continues at once, not after INTERVAL
                listed = fake.refresh(at + passes)
                if passes == 1:
                    self.assertIn(f"page={reached - 1}", listed[0])
                self.assertEqual(listed[0].split("since=")[1].split("&")[0], first[0].split("since=")[1].split("&")[0])
                passes += 1
                self.assertLess(passes, 10)
            self.assertEqual(fake.rows("SELECT COUNT(*) FROM prs"), [(11,)])
            self.assertEqual(fake.state()["through"], self.now + at)

    def test_an_unreadable_forgejo_pr_is_retried_without_blocking_the_pass(self):
        pulls = {2: OSError("500"), 3: dict(created_at="garbage")}
        with self.forgejo([[1, 2, 3], [4]], pulls) as fake:
            interval = fake.module.INTERVAL
            fake.refresh(0)
            self.assertEqual(fake.state()["through"], self.now)  # the pass completed
            self.assertEqual(fake.rows("SELECT number FROM prs ORDER BY number"), [(1,), (4,)])
            # Neither half of the malformed PR's record was written.
            self.assertEqual(fake.rows("SELECT number FROM forgejo_prs ORDER BY number"), [(1,), (4,)])
            fake.refresh(1)
            self.assertEqual(fake.requests, [])  # not due yet
            fake.refresh(interval)
            self.assertEqual(
                fake.rows("SELECT number,attempts,due FROM forgejo_retries ORDER BY number"),
                [(n, 2, self.now + 3 * interval) for n in (2, 3)],
            )
            # The retry reads the PR's current state, which its listing row no longer supplies.
            pulls[2] = dict(state="closed", merged=True, merged_at="2026-12-02T00:00:00Z")
            del pulls[3]
            fake.refresh(3 * interval)
            landed = datetime(2026, 12, 2, tzinfo=UTC).timestamp()
            self.assertEqual(
                fake.rows("SELECT number,state,landed FROM prs WHERE number IN (2,3) ORDER BY number"),
                [(2, "MERGED", landed), (3, "OPEN", None)],
            )
            self.assertEqual(fake.rows("SELECT * FROM forgejo_retries"), [])

    def test_a_broken_forgejo_listing_page_does_not_hold_up_due_retries(self):
        pulls = {1: OSError("500")}
        with self.forgejo([[1], OSError("500")], pulls) as fake:
            interval = fake.module.INTERVAL
            fake.refresh(0)
            self.assertEqual(fake.rows("SELECT number,attempts FROM forgejo_retries"), [(1, 1)])
            pulls.clear()
            self.assertEqual(len(fake.refresh(interval)), 2)  # page 2 still fails
            self.assertEqual(len(fake.errors), 1)
            self.assertEqual(fake.state()["pass"]["page"], 2)
            self.assertEqual(fake.rows("SELECT number,state FROM prs"), [(1, "OPEN")])
            self.assertEqual(fake.rows("SELECT * FROM forgejo_retries"), [])

    def test_a_known_forgejo_pr_with_an_unreadable_listing_row_keeps_its_retry(self):
        # More such rows than OUTAGE: they are malformed data, not an outage.
        numbers = [1, 2, 3, 4]
        pages, pulls = [numbers], {}

        def listed(merged_at):
            pull = dict(merged=True, merged_at=merged_at)
            return [dict(number=n, state="closed", title="t", closed_at=None, pull_request=pull) for n in numbers]

        with self.forgejo(pages, pulls) as fake:
            interval = fake.module.INTERVAL
            fake.refresh(0)
            pages[0] = listed("garbage")
            pulls.update({n: OSError("500") for n in numbers})
            fake.refresh(interval)
            self.assertEqual(fake.errors, [])
            self.assertEqual(fake.state()["through"], self.now + interval)
            # An observation that failed does not make the stored state look fresh.
            self.assertEqual(fake.rows("SELECT DISTINCT state,observed,checked FROM prs"), [("OPEN", *[self.now] * 2)])
            queued = "SELECT DISTINCT attempts,due FROM forgejo_retries"
            self.assertEqual(fake.rows(queued), [(1, self.now + 2 * interval)])
            merged = dict(state="closed", merged=True, merged_at="2026-12-02T00:00:00Z")
            pulls.update(dict.fromkeys(numbers, merged))
            fake.refresh(2 * interval)  # listed again, still malformed: the retry is due all the same
            self.assertEqual(
                fake.rows("SELECT DISTINCT state,observed FROM prs"), [("MERGED", self.now + 2 * interval)]
            )
            self.assertEqual(fake.rows(queued), [])

    def test_a_readable_forgejo_listing_row_ends_a_known_prs_retries(self):
        pages = [[1]]
        with self.forgejo(pages, {}) as fake:
            interval = fake.module.INTERVAL
            fake.refresh(0)
            pages[0] = [dict(number=1)]  # no state
            fake.refresh(interval)
            self.assertEqual(fake.rows("SELECT number,attempts FROM forgejo_retries"), [(1, 1)])
            pages[0] = [1]
            fake.refresh(2 * interval)
            self.assertFalse([p for p in fake.requests if p.startswith("/pulls/")])
            self.assertEqual(fake.rows("SELECT state,observed FROM prs"), [("OPEN", self.now + 2 * interval)])
            self.assertEqual(fake.rows("SELECT * FROM forgejo_retries"), [])

    def test_a_forgejo_listing_page_that_is_not_a_list_does_not_end_the_pass(self):
        for key, malformed in (("forgejo:x", None), ("forgejo:y", {})):
            pages = [[2], malformed]
            with self.subTest(malformed), self.forgejo(pages) as fake:
                fake.key = key
                fake.refresh(0)
                self.assertEqual(len(fake.errors), 1)
                self.assertNotIn("through", fake.state())
                pages[1] = [1]
                fake.refresh(1)
                self.assertEqual(fake.state()["through"], self.now)
                self.assertEqual(fake.rows(f"SELECT number FROM prs WHERE repo='{key}' ORDER BY number"), [(1,), (2,)])

    def test_a_forgejo_outage_does_not_queue_every_pr(self):
        numbers = list(range(1, 21))
        pulls = {n: OSError("down") for n in numbers}
        with self.forgejo([numbers], pulls) as fake:
            fake.refresh(0)
            self.assertEqual(len(fake.errors), 1)
            self.assertEqual(fake.rows("SELECT COUNT(*) FROM forgejo_retries"), [(fake.module.OUTAGE,)])
            pulls.clear()
            fake.refresh(1)
            fake.refresh(1 + 2 * fake.module.INTERVAL)
            self.assertEqual(fake.rows("SELECT COUNT(*) FROM prs"), [(20,)])

    def test_forgejo_progress_survives_a_crash_and_an_ownership_row_without_its_pr_is_repaired(self):
        pages = [[1], [2], RuntimeError("bug")]
        with self.forgejo(pages) as fake:
            with self.assertRaises(RuntimeError):
                fake.refresh(0)
            fake.db.rollback()
            self.assertEqual(fake.rows("SELECT number FROM prs ORDER BY number"), [(1,), (2,)])
            self.assertEqual(fake.state()["pass"]["page"], 2)
            pages[2] = []
            fake.refresh(1)
            fake.db.execute("DELETE FROM prs WHERE number=1")  # what an earlier version could leave
            fake.refresh(2)
            self.assertEqual(fake.rows("SELECT number,state FROM prs WHERE number=1"), [(1, "OPEN")])

    def test_forgejo_checkpoints_are_kept_per_repository(self):
        def legacy(fake, value, *repos):
            fake.db.execute("DELETE FROM meta WHERE key LIKE 'forgejo_prs%'")
            fake.db.execute("DELETE FROM forgejo_prs")
            fake.db.executemany("INSERT INTO forgejo_prs VALUES (?,1,NULL)", [(repo,) for repo in repos])
            fake.db.execute("INSERT INTO meta VALUES ('forgejo_prs',?)", (json.dumps(value),))

        at = 2 * 86400
        with self.forgejo([[1]]) as fake:
            fake.refresh(0)
            # Named, or unnamed with one recorded repository: the watermark is kept.
            for value in (dict(repo="forgejo:x", through=self.now), dict(through=self.now)):
                legacy(fake, value, "forgejo:x")
                self.assertIn("since=", fake.refresh(at)[0])
            # Another repository's, or of unknown origin: this repository starts with a full pass.
            legacy(fake, dict(through=self.now), "forgejo:y")
            self.assertNotIn("since=", fake.refresh(at)[0])
            self.assertEqual(fake.rows("SELECT COUNT(*) FROM meta WHERE key='forgejo_prs:forgejo:y'"), [(1,)])
            legacy(fake, dict(through=self.now), "forgejo:x", "forgejo:y")
            self.assertNotIn("since=", fake.refresh(at)[0])
            # Switching repositories and back resumes each one's own checkpoint.
            fake.key = "forgejo:z"
            self.assertNotIn("since=", fake.refresh(at)[0])
            fake.key = "forgejo:x"
            self.assertIn("since=", fake.refresh(2 * at)[0])

    def test_an_endless_forgejo_listing_stops_at_the_page_cap(self):
        with self.forgejo([[1]] * 20) as fake, patch.object(fake.module, "MAX_PAGES", 5):
            self.assertEqual(len(fake.refresh(0)), 5)
            self.assertEqual(len(fake.errors), 1)
            self.assertNotIn("through", fake.state())  # the cap is not the end of the listing

    def test_a_forgejo_listing_whose_last_page_is_just_below_the_cap_completes(self):
        with self.forgejo([[1], [2], [3], [4]]) as fake, patch.object(fake.module, "MAX_PAGES", 5):
            fake.refresh(0)
            self.assertEqual(fake.errors, [])
            self.assertEqual(fake.state()["through"], self.now)

    def test_forgejo_retry_delays_double_up_to_a_day(self):
        with self.forgejo([[1]], {1: OSError("500")}) as fake:
            at, delays = 0, []
            for _ in range(11):
                fake.refresh(at)
                due = fake.rows("SELECT due FROM forgejo_retries")[0][0] - self.now
                delays.append(round(due - at))
                at = due
            interval = fake.module.INTERVAL
            self.assertEqual(delays[:4], [interval, 2 * interval, 4 * interval, 8 * interval])
            self.assertEqual(delays[-1], fake.module.RETRY_MAX)

    def test_scattered_forgejo_failures_are_not_an_outage(self):
        pulls = {n: OSError("500") for n in (1, 2, 4, 5)}
        with self.forgejo([[1, 2, 3, 4, 5, 6]], pulls) as fake:
            fake.refresh(0)
            self.assertEqual(fake.errors, [])
            self.assertEqual(fake.rows("SELECT number FROM prs ORDER BY number"), [(3,), (6,)])
            self.assertEqual(fake.rows("SELECT COUNT(*) FROM forgejo_retries"), [(4,)])

    def test_forgejo_retries_stop_at_an_outage(self):
        pulls = {n: OSError("500") for n in (1, 2, 4, 5)}
        with self.forgejo([[1, 2, 3, 4, 5, 6]], pulls) as fake:
            fake.refresh(0)
            fake.refresh(fake.module.INTERVAL)
            self.assertEqual(sum(p.startswith("/pulls/") for p in fake.requests), fake.module.OUTAGE)
            # The one not reached stays due.
            self.assertEqual(fake.rows("SELECT number FROM forgejo_retries WHERE attempts=1"), [(5,)])

    def test_a_forgejo_pr_too_slow_for_the_retry_budget_backs_off(self):
        with self.forgejo([[1, 2]], {1: OSError("500"), 2: OSError("500")}) as fake:
            fake.refresh(0)
            # Leave no listing work, so only the retries spend the clock.
            state = dict(fake.state(), attempted=self.now + fake.module.INTERVAL)
            fake.module._save(fake.db, fake.key, state)
            fake.cost = 60
            fake.refresh(fake.module.INTERVAL)
            self.assertEqual(fake.rows("SELECT number,attempts FROM forgejo_retries ORDER BY number"), [(1, 2), (2, 1)])

    def test_a_failed_incremental_forgejo_pass_waits_and_a_failed_backfill_does_not(self):
        pages = [OSError("down")]
        with self.forgejo(pages) as fake:
            self.assertEqual(len(fake.refresh(0)), 1)
            self.assertEqual(len(fake.refresh(1)), 1)
            pages[0] = [1]
            fake.refresh(2)
            pages[0] = OSError("down")
            at = 2 + fake.module.INTERVAL
            self.assertEqual(len(fake.refresh(at)), 1)
            self.assertEqual(fake.refresh(at + 1), [])
            pages[0] = [1]
            self.assertEqual(len(fake.refresh(at + fake.module.INTERVAL)), 2)
            self.assertEqual(fake.state()["through"], self.now + at)  # still the window that failed

    def test_a_failed_overlap_page_keeps_an_incremental_forgejo_checkpoint(self):
        pages = [[1]]
        with self.forgejo(pages) as fake:
            fake.refresh(0)
            interval = fake.module.INTERVAL
            pages[:] = [[1], [2], OSError("slow page")]
            fake.refresh(interval)
            self.assertEqual(fake.state()["pass"]["page"], 3)
            pages[1] = OSError("slow page")
            fake.refresh(2 * interval)
            self.assertEqual(fake.state()["pass"]["page"], 3)
            pages[1:] = [[2], [3]]
            self.assertIn("page=2", fake.refresh(3 * interval)[0])
            self.assertEqual(fake.rows("SELECT COUNT(*) FROM prs"), [(3,)])

    def test_another_hosts_forgejo_pr_is_read_once_and_not_counted(self):
        other = dict(head=dict(label="roadmap/x-fleet-1752e85b-1", ref="r", sha="s"))
        with self.forgejo([[1, 2]], {2: other}) as fake:
            fake.refresh(0)
            self.assertEqual(fake.rows("SELECT number FROM prs"), [(1,)])
            self.assertEqual(fake.rows("SELECT worker FROM forgejo_prs WHERE number=2"), [(None,)])
            fake.refresh(fake.module.INTERVAL)
            self.assertFalse([p for p in fake.requests if p.startswith("/pulls/")])
            self.assertEqual(fake.rows("SELECT * FROM forgejo_retries"), [])  # not mistaken for a lost row

    def test_a_queued_forgejo_pr_listed_again_waits_for_its_retry(self):
        with self.forgejo([[1]], {1: OSError("500")}) as fake:
            interval = fake.module.INTERVAL
            fake.refresh(0)
            fake.refresh(interval)  # the second failure: due after two more intervals
            self.assertEqual(len(fake.refresh(2 * interval)), 2)
            self.assertFalse([p for p in fake.requests if p.startswith("/pulls/")])

    def test_forgejo_landings_are_recognised_from_listings_and_retries_alike(self):
        from tauceti_worker.activity_forgejo import BORS_MERGED_PREFIX, _observation

        at = "2026-12-02T00:00:00Z"
        epoch = datetime(2026, 12, 2, tzinfo=UTC).timestamp()
        for title, state, merged, expected in (
            ("feat: a", "open", False, ("OPEN", None)),
            ("feat: a", "closed", False, ("CLOSED", None)),
            ("feat: a", "closed", True, ("MERGED", epoch)),
            (BORS_MERGED_PREFIX + "feat: a", "closed", False, ("CLOSED", epoch)),
        ):
            merge = dict(merged=merged, merged_at=at if merged else None)
            item = dict(title=title, state=state, closed_at=at if state == "closed" else None)
            with self.subTest(expected):
                self.assertEqual(_observation(dict(item, pull_request=merge)), expected)
                self.assertEqual(_observation(dict(item, **merge)), expected)

    def test_a_complete_forgejo_pass_refreshes_unlisted_open_prs_only(self):
        closed = dict(number=2, state="closed", title="t", closed_at="2026-12-02T00:00:00Z", pull_request={})
        pages = [[1, closed, 3]]
        with self.forgejo(pages) as fake:
            fake.refresh(0)
            fake.db.execute("UPDATE prs SET observed=? WHERE number=3", (self.now + 10**6,))
            pages[:] = []
            fake.refresh(fake.module.INTERVAL)
            self.assertEqual(
                fake.rows("SELECT number,observed FROM prs ORDER BY number"),
                [(1, self.now + fake.module.INTERVAL), (2, self.now), (3, self.now + 10**6)],
            )

    def test_an_unfinished_forgejo_backfill_of_an_earlier_version_resumes(self):
        with self.forgejo([[1], [2], [3], [4]]) as fake:
            fake.refresh(0)
            fake.db.execute("DELETE FROM meta WHERE key LIKE 'forgejo_prs%'")
            old = dict(repo=fake.key, attempted=self.now, backfill=dict(started=self.now - 50, page=3))
            fake.db.execute("INSERT INTO meta VALUES ('forgejo_prs',?)", (json.dumps(old),))
            listed = fake.refresh(1)
            self.assertIn("page=2", listed[0])
            self.assertNotIn("since=", listed[0])
            self.assertEqual(fake.state()["through"], self.now - 50)

    def test_a_malformed_forgejo_listing_keeps_known_data_and_the_checkpoint(self):
        pages = [[1]]
        with self.forgejo(pages) as fake:
            fake.refresh(0)
            for broken in (ValueError("not JSON"), [dict(title="no number")]):
                pages[0] = broken
                fake.refresh(fake.module.INTERVAL)
                self.assertEqual(len(fake.errors), 1)
                self.assertEqual(fake.rows("SELECT number,state FROM prs"), [(1, "OPEN")])
                self.assertEqual(fake.state()["through"], self.now)
                fake.module._save(fake.db, fake.key, dict(through=self.now))  # due again

    def test_a_truncated_forgejo_response_is_a_read_failure(self):
        import http.client

        from tauceti_worker import activity_forgejo

        class Response(io.BytesIO):
            def read(self, *args):
                raise http.client.IncompleteRead(b"[")

        with patch("urllib.request.urlopen", return_value=Response()), self.assertRaises(OSError):
            activity_forgejo._get(activity_forgejo.repository({}), "/issues")

    def test_landed_forgejo_prs_record_lean_loc_and_review_passes_once(self):
        from tauceti_worker import activity_forgejo

        machine = "11e2756f00000000"
        config = Path(self.tmp.name) / "workers.toml"
        config.write_text('version = 1\n[[workers]]\nid = "w"\nforgejo = true\nnew_pr_forge = "forgejo"\n')

        def iso(at):
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))

        def board(round, head):
            meta = json.dumps(dict(round=round, head_sha=head, mode="commit"))
            return dict(body=f"<!--tauceti-scoreboard-->\nScores\n<!--tauceti-meta:v1 {meta}-->")

        bors = activity_forgejo.BORS_MERGED_PREFIX
        landed = dict(state="closed", closed_at=iso(self.now - 1800), pull_request=dict(merged=False))
        issues = [dict(landed, number=n, title=bors + "feat: x") for n in (6, 8)]
        files = {
            6: [
                dict(filename="A.lean", additions=300, deletions=2),
                dict(filename="B.lean", additions=50, deletions=0),
                dict(filename="README.md", additions=7, deletions=1),
            ],
            8: [dict(filename="C.lean", additions=10, deletions=0)],  # The listing misses a file.
        }
        totals = {6: (357, 3), 8: (20, 0)}
        comments = {6: [dict(body="LGTM"), board(1, "old"), board(2, "final")], 8: [board(1, "final")]}
        requests = []

        def get(repo, path, timeout=10):
            requests.append(path)
            if path.startswith("/issues?"):
                return issues if "page=1" in path else []
            number = int(path.split("/")[2].split("?")[0])
            if path.endswith("/files?limit=50&page=1"):
                return files[number]
            if path.endswith("/comments"):
                return comments[number]
            if "?" in path:
                return []
            head = dict(label=f"roadmap/x-fleet-11e2756f-{number}", ref=f"refs/pull/{number}/head", sha="final")
            additions, deletions = totals[number]
            return dict(
                number=number, created_at=iso(self.now - 3600), head=head, additions=additions, deletions=deletions
            )

        with (
            patch.dict(os.environ, {"TAUCETI_FLEET_MACHINE_ID": machine}),
            patch.object(activity_forgejo, "_get", side_effect=get),
            patch.object(a, "observe", return_value=None),
        ):
            a.prepare(config, now=self.now + 1)
            costs = a.cached(group=machine)["summary"]["costs"]["windows"]["24h"]
            self.assertEqual((costs["known_loc_prs"], costs["missing_loc_prs"]), (1, 1))
            self.assertEqual(costs["landed_loc_added"], 350)
            with contextlib.closing(a._connect()) as db:
                counts = dict(db.execute("SELECT number,count FROM pr_review_counts").fetchall())
            self.assertEqual(counts, {6: 3, 8: 1})
            # Measured PRs are not read again; the incomplete one waits for its retry.
            requests.clear()
            a.prepare(config, now=self.now + 2)
            self.assertEqual([p for p in requests if p.startswith("/pulls/")], [])
            files[8].append(dict(filename="D.lean", additions=10, deletions=0))
            a.prepare(config, now=self.now + 2 + activity_forgejo.RETRY)
            costs = a.cached(group=machine)["summary"]["costs"]["windows"]["24h"]
            self.assertEqual((costs["known_loc_prs"], costs["missing_loc_prs"]), (2, 0))
            self.assertEqual(costs["landed_loc_added"], 370)

    def test_forgejo_review_passes_skip_malformed_boards_and_reject_unsafe_counters(self):
        from tauceti_worker.activity_forgejo import review_passes

        def board(meta):
            return dict(body=f"<!--tauceti-scoreboard-->\n<!--tauceti-meta:v1 {meta}-->")

        good = board(json.dumps(dict(round=2, head_sha="h")))
        self.assertEqual(review_passes([board("{not json"), good], "h"), 2)
        self.assertIsNone(review_passes([good], "other"))
        self.assertIsNone(review_passes([board(json.dumps(dict(round=2**63, head_sha="h")))], "h"))
        self.assertIsNone(review_passes([good, board(json.dumps(dict(round=2**53 - 2, head_sha="h")))], "h"))

    def test_failing_forgejo_measurement_does_not_block_older_landings(self):
        import urllib.error

        from tauceti_worker import activity_forgejo

        with contextlib.closing(a._connect()) as db, db:
            for number, age in ((1, 100), (2, 200)):
                db.execute(
                    "INSERT INTO prs(repo,number,worker,scope,created,landed,state) VALUES (?,?,?,?,?,?,'CLOSED')",
                    ("forgejo:x", number, "w", "m", self.now - 1000, self.now - age),
                )
        reads = []

        def get(repo, path, timeout=10):
            reads.append(path)
            if path.startswith("/pulls/1"):
                raise urllib.error.HTTPError(path, 500, "server error", {}, None)
            if path == "/pulls/2":
                return dict(head=dict(sha="h2"), additions=1, deletions=0)
            if path.startswith("/pulls/2/files"):
                return [dict(filename="A.lean", additions=1, deletions=0)] if "page=1" in path else []
            return []

        env = dict(TAUCETI_FORGEJO_ORIGIN="https://forge.invalid")
        with (
            contextlib.closing(a._connect()) as db,
            patch.object(activity_forgejo, "repository", return_value=SimpleNamespace(key="forgejo:x")),
            patch.object(activity_forgejo, "_get", side_effect=get),
        ):
            for at in (self.now, self.now + 1):
                activity_forgejo.measure(db, at, [], env)
            self.assertEqual([tuple(r) for r in db.execute("SELECT number,added FROM pr_loc")], [(2, 1)])
        # The failed PR waits for its retry instead of being read on every pass.
        self.assertEqual(reads.count("/pulls/1"), 1)

    def test_forgejo_first_measurement_exhausting_the_remaining_budget_is_not_an_outage(self):
        from tauceti_worker import activity_forgejo

        clock = [0.0]

        def get(repo, path, timeout=10):
            if path == "/pulls/1":
                clock[0] += 9
                return dict(head=dict(sha="h1"), additions=0, deletions=0)
            self.assertEqual(timeout, 1)
            clock[0] += timeout
            raise TimeoutError("timed out")

        errors = []
        with (
            contextlib.closing(a._connect()) as db,
            patch.object(activity_forgejo, "repository", return_value=SimpleNamespace(key="forgejo:x")),
            patch.object(activity_forgejo, "_get", side_effect=get),
            patch.object(activity_forgejo.time, "monotonic", side_effect=lambda: clock[0]),
            db,
        ):
            db.execute(
                "INSERT INTO prs(repo,number,worker,scope,created,landed,state) VALUES (?,?,?,?,?,?,'CLOSED')",
                ("forgejo:x", 1, "w", "m", self.now - 1000, self.now - 100),
            )
            activity_forgejo.measure(db, self.now, errors, {})
            self.assertEqual(errors, [])
            self.assertEqual(db.execute("SELECT checked FROM pr_review_counts").fetchone()[0], self.now)

    def test_forgejo_read_cut_short_by_the_pass_budget_is_not_a_failure(self):
        from tauceti_worker import activity_forgejo

        with contextlib.closing(a._connect()) as db, db:
            for number, age in ((1, 100), (2, 200)):
                db.execute(
                    "INSERT INTO prs(repo,number,worker,scope,created,landed,state) VALUES (?,?,?,?,?,?,'CLOSED')",
                    ("forgejo:x", number, "w", "m", self.now - 1000, self.now - age),
                )
        clock = [0.0]

        def get(repo, path, timeout=10):
            if path.startswith("/pulls/1") or path.startswith("/issues/1"):
                clock[0] += 3  # PR 1 is slow but completes; PR 2's read then meets the budget.
                if path == "/pulls/1":
                    return dict(head=dict(sha="h1"), additions=0, deletions=0)
                return []
            clock[0] += timeout
            raise TimeoutError("timed out")

        def run():
            errors = []
            with (
                contextlib.closing(a._connect()) as db,
                patch.object(activity_forgejo, "repository", return_value=SimpleNamespace(key="forgejo:x")),
                patch.object(activity_forgejo, "_get", side_effect=get),
                patch.object(activity_forgejo.time, "monotonic", side_effect=lambda: clock[0]),
                db,
            ):
                activity_forgejo.measure(db, self.now, errors, {})
                return errors, [r[0] for r in db.execute("SELECT number FROM pr_review_counts ORDER BY number")]

        # PR 2 is cut short by the budget: no error, and no attempt recorded.
        self.assertEqual(run(), ([], [1]))
        # Next pass PR 2 comes first with a whole budget; it still cannot finish, so it backs off.
        self.assertEqual(run(), (["Forgejo PR measurements unavailable; normal refresh will retry"], [1, 2]))

    def test_missing_finishes_show_start_windows_latest_round_and_scope(self):
        # These were all discovered together. Recent counts must use their
        # recorded starts, never pretend discovery is the interruption time.
        with contextlib.closing(a._connect()) as db, db:
            for rid, age, scope in (
                ("recent", 60, "machine"),
                ("hour-boundary", 3600, "machine"),
                ("day-boundary", 86400, "machine"),
                ("old", 86401, "machine"),
                ("unknown-start", None, "machine"),
                ("other-host", 1, "other"),
            ):
                db.execute(
                    "INSERT INTO rounds(id,worker,scope,kind,started,outcome) "
                    "VALUES (?,'worker',?,'fix',?,'interrupted-unfinished')",
                    (rid, scope, self.now - age if age is not None else None),
                )
        a.prepare(now=self.now)
        value = a.cached(group="machine")
        s = value["summary"]
        self.assertEqual(s["interrupted_unfinished"], 5)
        self.assertEqual(s["rounds"]["total"], {})
        self.assertEqual(
            s["interrupted_unfinished_details"],
            dict(started_1h=2, started_24h=3, latest=dict(round_id="recent", worker="worker", started=self.now - 60)),
        )
        with contextlib.redirect_stdout(io.StringIO()) as output:
            a.display(value)
        self.assertIn("Round reporting gaps: 2 in 1h; 3 in 24h (by start time)", output.getvalue())
        self.assertIn("latest start 1m ago", output.getvalue())
        self.assertIn("worker, round recent", output.getvalue())
        self.assertIn("excluded from finished totals", output.getvalue())
        self.assertNotIn("all time", output.getvalue())

        # A delayed finish reconciles the round rather than leaving a permanent
        # interruption warning or counting it in both categories.
        self.finish(0, kind="fix", rid="recent")
        a.prepare(now=self.now)
        s = a.cached(group="machine")["summary"]
        self.assertEqual(s["interrupted_unfinished"], 4)
        self.assertEqual(s["interrupted_unfinished_details"]["started_1h"], 1)
        self.assertEqual(s["interrupted_unfinished_details"]["latest"]["round_id"], "hour-boundary")
        self.assertEqual(s["rounds"]["total"]["fix"]["finished"], 1)

    def test_missing_finish_fleet_totals_and_older_summaries(self):
        from tauceti_worker import activity_summary

        a.prepare(now=self.now)
        one, two = a.cached(), a.cached()
        for value, count, age, rid in ((one, 3, 20, "one"), (two, 5, 10, "two")):
            value["summary"]["interrupted_unfinished"] = count
            value["summary"]["interrupted_unfinished_details"] = dict(
                started_1h=1, started_24h=2, latest=dict(started=self.now - age, worker=rid, round_id=rid)
            )
        combined = activity_summary.combine([one, two])
        self.assertEqual(combined["summary"]["interrupted_unfinished"], 8)
        detail = combined["summary"]["interrupted_unfinished_details"]
        self.assertEqual((detail["started_1h"], detail["started_24h"]), (2, 4))
        self.assertEqual(detail["latest"]["round_id"], "two")

        del two["summary"]["interrupted_unfinished_details"]
        for values in ([two], [one, two], [one, dict(available=False)]):
            value = activity_summary.combine(values)
            self.assertNotIn("interrupted_unfinished_details", value["summary"])
            with contextlib.redirect_stdout(io.StringIO()) as output:
                a.display(value)
            self.assertIn("historical; recent counts unavailable", output.getvalue())
            self.assertNotIn("latest start", output.getvalue())

    def test_old_reporting_gaps_are_quiet_and_recent_history_is_compact(self):
        self.finish(0)
        a.prepare(now=self.now)
        value = a.cached()
        s = value["summary"]
        s["interrupted_unfinished"] = 176
        detail = dict(
            started_1h=0,
            started_24h=14,
            latest=dict(started=self.now - 13 * 3600, worker="worker", round_id="long-round-identity"),
        )
        s["interrupted_unfinished_details"] = detail
        with patch("tauceti_worker.activity_summary.time.time", return_value=self.now):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                a.display(value)
            self.assertIn(
                "Round reporting gaps: 0 in 1h; 14 in 24h (by start time); latest start 13h ago", output.getvalue()
            )
            self.assertNotIn("long-round-identity", output.getvalue())
            detail["started_24h"] = 0
            with contextlib.redirect_stdout(io.StringIO()) as output:
                a.display(value)
            self.assertNotIn("Round reporting gaps", output.getvalue())
        self.assertEqual(s["interrupted_unfinished"], 176)

    def test_transport_wait_is_not_counted_as_a_failed_round(self):
        from tauceti_worker.config import Die

        r = a.Round("worker")
        with patch("tauceti_worker.github_transport.blocking_event_since", return_value={"reset": self.now + 60}):
            r.finish(Die("GitHub quota wait"))
        a.prepare(now=time.time())
        self.assertEqual(a.cached()["summary"]["rounds"]["total"], {})

    def test_transport_wait_with_no_eligible_target_is_a_wait(self):
        from tauceti_worker.config import NoEligibleTarget

        r = a.Round("worker")
        r.select("roadmap")
        with patch("tauceti_worker.github_transport.blocking_event_since", return_value={"reset": self.now + 60}):
            r.finish(NoEligibleTarget("the target list offers nothing to author"))
        a.prepare(now=time.time())
        self.assertEqual(a.cached()["summary"]["rounds"]["total"], {})

    def test_missing_stale_and_failed_server_do_not_fallback_or_retry_early(self):
        a.emit("pr_created", repository="org/repo", pr=7)
        a.emit("pr_created", repository="org/repo", pr=8)
        env = {
            "TAUCETI_GITHUB_STATE_URL": "https://state.example",
            "TAUCETI_GITHUB_STATE_TOKEN_FILE": "/not-read-by-mock",
        }
        response = dict(prs=[dict(number=7, state="OPEN", observed_at=(self.now - 10000) * 1000)], missing=[8])
        with patch.dict(os.environ, env), patch.object(a, "observe", return_value=response) as observation:
            a.prepare(now=self.now + 1)
            a.prepare(now=self.now + 61)
            self.assertEqual(observation.call_count, 1)
        s = a.cached()["summary"]
        self.assertEqual(s["open_prs"], 1)
        self.assertEqual(s["unknown_prs"], 1)
        self.assertLess(s["pr_observed_at"], self.now - 9000)
        with patch.dict(os.environ, env), patch.object(a, "observe", side_effect=OSError("offline")) as observation:
            a.prepare(now=self.now + 302)
            a.prepare(now=self.now + 362)
            self.assertEqual(observation.call_count, 1)
        self.assertEqual(a.cached()["summary"]["open_prs"], 1)

    def test_missing_loc_uses_exact_git_comparison_in_normal_refresh(self):
        a.emit("pr_created", repository="org/repo", pr=7)
        head, base = "a" * 40, "b" * 40
        response = dict(
            prs=[
                dict(number=7, state="OPEN", observed_at=self.now * 1000, head_sha=head, base_sha=base, lean_loc=None)
            ],
            missing=[],
        )
        env = {
            "TAUCETI_GITHUB_STATE_URL": "https://state.example",
            "TAUCETI_GITHUB_STATE_TOKEN_FILE": "/not-read-by-mock",
        }
        with (
            patch.dict(os.environ, env),
            patch.object(a, "observe", return_value=response),
            patch.object(
                a.activity_git, "measure", return_value={7: dict(added=17, deleted=3, head_sha=head)}
            ) as measure,
        ):
            a.prepare(now=self.now + 1)
            a.prepare(now=self.now + 61)
        self.assertEqual(measure.call_count, 1)
        with contextlib.closing(a._connect()) as db:
            row = db.execute("SELECT head,added,deleted FROM pr_loc WHERE repo='org/repo' AND number=7").fetchone()
            self.assertEqual(tuple(row), (head, 17, 3))

    def test_read_and_display_do_not_open_database_or_network(self):
        self.finish(10)
        a.prepare(now=self.now)
        with (
            patch.object(a, "_connect", side_effect=AssertionError("SQL on read")),
            patch.object(a, "observe", side_effect=AssertionError("network on read")),
        ):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                a.display(a.cached())
        self.assertIn("All time", output.getvalue())

    def test_repository_access_failure_is_explicit_without_github_fallback(self):
        a.emit("pr_created", repository="org/roadmap", pr=7)
        env = {
            "TAUCETI_GITHUB_STATE_URL": "https://state.example",
            "TAUCETI_GITHUB_STATE_TOKEN_FILE": "/not-read-by-mock",
        }
        error = a.urllib.error.HTTPError("https://state.example/v1/activity", 403, "Forbidden", {}, None)
        self.addCleanup(error.close)
        with patch.dict(os.environ, env), patch.object(a, "observe", side_effect=error) as observation:
            a.prepare(now=self.now + 1)
            a.prepare(now=self.now + 61)
        self.assertEqual(observation.call_count, 1)
        self.assertIn(
            "Shared PR observations unavailable for org/roadmap (HTTP 403; repository unavailable or access denied); retaining last-known data",
            a.cached()["errors"],
        )
        with contextlib.redirect_stdout(io.StringIO()) as output:
            a.display(a.cached())
        self.assertIn(
            "PR reporting: org/roadmap access denied (HTTP 403); open/landed counts may be stale", output.getvalue()
        )
        self.assertIn("Retrying in background", output.getvalue())

    def test_unmirrored_repository_is_not_observed_and_leaves_refresh_work(self):
        a.emit("pr_created", repository="TauCetiProject/TauCetiRoadmap", pr=7)
        env = {
            "TAUCETI_GITHUB_STATE_URL": "https://state.example",
            "TAUCETI_GITHUB_STATE_TOKEN_FILE": "/not-read-by-mock",
        }
        with (
            patch.dict(os.environ, env),
            patch.object(a, "observe", side_effect=AssertionError("github-state no longer holds Roadmap")),
        ):
            a.prepare(now=self.now + 1)
        with contextlib.closing(a._connect()) as db:
            pending = db.execute(
                "SELECT 1 FROM report_pr_refresh WHERE repo='TauCetiProject/TauCetiRoadmap' AND next_at IS NOT NULL"
            ).fetchall()
        self.assertEqual(pending, [])
        self.assertEqual(a.cached()["errors"], [])

    def test_observation_errors_expire_without_refresh_work_and_survive_retry_delay(self):
        a.emit("pr_created", repository="org/roadmap", pr=7)
        a.prepare(now=self.now)
        with contextlib.closing(a._connect()) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO meta VALUES ('observation_errors',?)",
                (json.dumps({"org/repo": "orphan warning", "org/roadmap": "real warning"}),),
            )
        with patch.object(a, "observe", side_effect=AssertionError("No retry before due")):
            a.prepare(now=self.now + 60)
        self.assertEqual(a.cached()["errors"], ["real warning"])
        with contextlib.closing(a._connect()) as db, db:
            db.execute("UPDATE report_pr_refresh SET next_at=NULL WHERE repo='org/roadmap'")
        a.prepare(now=self.now + 61)
        self.assertEqual(a.cached()["errors"], [])

    def test_repository_warning_only_reaches_affected_workers_and_groups(self):
        self.finish(0)
        a.emit("pr_created", repository="TauCetiProject/TauCeti", pr=1)
        a.emit(
            "pr_activity", repository="org/repo", pr=7, worker="other-worker", group="other-machine", activity="review"
        )
        a.prepare(now=self.now)
        with contextlib.closing(a._connect()) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO meta VALUES ('observation_errors',?)",
                (json.dumps({"org/repo": "unrelated repository access failure"}),),
            )
        a.prepare(now=self.now + 60)
        self.assertEqual(a.cached(worker="worker")["errors"], [])
        self.assertEqual(a.cached(group="machine")["errors"], [])
        self.assertEqual(a.cached(worker="other-worker")["errors"], ["unrelated repository access failure"])
        self.assertEqual(a.cached(group="other-machine")["errors"], ["unrelated repository access failure"])
        self.assertEqual(a.cached()["errors"], ["unrelated repository access failure"])

    def test_pr_freshness_excludes_settled_history_and_respects_scope(self):
        old = self.now - 3 * 86400
        with contextlib.closing(a._connect()) as db, db:
            for number, state, landed, observed, created, worker, scope in (
                (1, "CLOSED", None, old, old, "worker", "machine"),
                (2, "OPEN", old, old, old, "worker", "machine"),
                (3, "MERGED", old, old, old, "worker", "machine"),
                (4, "OPEN", None, self.now - 2700, old, "worker", "machine"),
                (5, None, None, None, self.now - 300, "worker", "machine"),
                (6, "OPEN", None, old, old, "other", "other-machine"),
            ):
                db.execute(
                    "INSERT INTO prs(repo,number,state,landed,observed,created,worker,scope) VALUES ('org/repo',?,?,?,?,?,?,?)",
                    (number, state, landed, observed, created, worker, scope),
                )
            for column, identity in (("scope", "machine"), ("worker", "worker")):
                summary = a._summary(db, self.now, column, identity)
                self.assertEqual(summary["pr_observed_at"], old)  # Raw historical evidence is preserved.
                self.assertEqual(
                    summary["pr_freshness"], dict(observed_at=self.now - 2700, missing_since=self.now - 300)
                )
                with (
                    patch.object(a.time, "time", return_value=self.now),
                    contextlib.redirect_stdout(io.StringIO()) as out,
                ):
                    a.display(dict(available=True, summary=summary))
                self.assertNotIn("PR evidence:", out.getvalue())
            self.assertEqual(a._summary(db, self.now)["pr_freshness"]["observed_at"], old)

    def test_pr_evidence_warns_only_after_two_hours_without_refreshing(self):
        with contextlib.closing(a._connect()) as db, db:
            summary = a._summary(db, self.now)
        summary["pr_observed_at"] = self.now - 3 * 86400
        summary["pr_checked_at"] = self.now  # A recent read attempt cannot renew stored evidence.
        for freshness, expected in (
            (None, None),  # Legacy summaries cannot distinguish current data from history.
            (dict(observed_at=None, missing_since=None), None),
            (dict(observed_at=self.now - 7200, missing_since=self.now - 7200), None),
            (dict(observed_at=self.now - 7201, missing_since=None), "oldest unresolved PR observation 2h 0m"),
            (dict(observed_at=None, missing_since=self.now - 47 * 3600), "without an observation; created 47h 0m"),
        ):
            with self.subTest(freshness=freshness):
                if freshness is None:
                    summary.pop("pr_freshness", None)
                else:
                    summary["pr_freshness"] = freshness
                with (
                    patch.object(a.time, "time", return_value=self.now),
                    patch.object(a, "_connect", side_effect=AssertionError("SQL on display")),
                    patch.object(a, "observe", side_effect=AssertionError("network on display")),
                    contextlib.redirect_stdout(io.StringIO()) as out,
                ):
                    a.display(dict(available=True, summary=summary))
                if expected:
                    self.assertIn(expected, out.getvalue())
                    self.assertIn("stale; expected within 2h", out.getvalue())
                else:
                    self.assertNotIn("PR evidence:", out.getvalue())

    def test_pr_freshness_combines_hosts_without_using_legacy_history(self):
        with contextlib.closing(a._connect()) as db, db:
            summary = a._summary(db, self.now)
        legacy = dict(summary)
        legacy.pop("pr_freshness")
        legacy["pr_observed_at"] = self.now - 3 * 86400
        recent = dict(summary, pr_freshness=dict(observed_at=self.now - 2700, missing_since=None))
        stale = dict(summary, pr_freshness=dict(observed_at=self.now - 10800, missing_since=self.now - 86400))
        for hosts, expected in (
            ([legacy, recent], recent["pr_freshness"]),
            ([recent, stale, legacy], stale["pr_freshness"]),
            ([legacy], dict(observed_at=None, missing_since=None)),
        ):
            combined = a.activity_summary.combine([dict(available=True, summary=s) for s in hosts])
            self.assertEqual(combined["summary"]["pr_freshness"], expected)
        # Age is evaluated when reading the cache, even if it crosses the limit
        # without another preparation pass.
        with (
            patch.object(a.time, "time", return_value=self.now + 7201),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            a.display(a.activity_summary.combine([dict(available=True, summary=recent)]))
        self.assertIn("oldest unresolved PR observation", out.getvalue())

    def test_bors_requires_exact_head_and_verified_main_landing(self):
        a.emit("pr_created", repository="org/repo", pr=7)
        a.prepare(now=self.now)
        with contextlib.closing(a._connect()) as db, db:
            db.execute("UPDATE prs SET state='CLOSED',head='right'")
        path = Path(self.tmp.name) / "ci.sqlite"
        with contextlib.closing(sqlite3.connect(path)) as db, db:
            db.executescript(
                "CREATE TABLE merge_builds(repo TEXT,members_json TEXT,head_sha TEXT,landed INTEGER);CREATE TABLE main_landings(repo TEXT,head_sha TEXT,landed_at TEXT);"
            )
            db.execute(
                "INSERT INTO merge_builds VALUES (?,?,?,1)",
                ("org/repo", json.dumps([dict(pr=7, head_sha="wrong")]), "batch"),
            )
            db.execute("INSERT INTO main_landings VALUES ('org/repo','batch','2026-10-19T00:00:00Z')")
        with patch.dict(os.environ, TAUCETI_ACTIVITY_BORS_DB=str(path)):
            a.prepare(now=self.now)
            self.assertEqual(a.cached()["summary"]["unknown_landings"], 0)
            self.assertEqual(a.cached()["summary"]["pr_windows"]["total"]["landed"], 0)
            with contextlib.closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE merge_builds SET members_json=?", (json.dumps([dict(pr=7, head_sha="right")]),))
            a.prepare(now=self.now)
        self.assertEqual(a.cached()["summary"]["pr_windows"]["total"]["landed"], 1)

    def test_normal_refresh_imports_coordination_after_cursor_migration(self):
        journal = Path(os.environ["TAUCETI_FLEET_EVENTS"])
        event = dict(
            version=1,
            kind="review_coordination",
            id="native-start",
            at=self.now,
            worker="worker",
            machine_id="machine",
            git_held=True,
        )
        journal.write_text(json.dumps(event) + "\n")
        with contextlib.closing(a._connect()) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO cursors VALUES (?,?,?)",
                (str(journal), journal.stat().st_ino, journal.stat().st_size),
            )
            db.execute("DELETE FROM meta WHERE key='coordination_journal_schema'")
        a.prepare(now=self.now)
        a.prepare(now=self.now)
        self.assertEqual(a.cached()["summary"]["local_coordination"]["24h"], dict(started=1, git_held=1))

    def test_backfill_ignores_resource_receipts(self):
        logs = Path(self.tmp.name) / "logs" / "worker"
        logs.mkdir(parents=True)
        path = logs / "resources.jsonl"
        rows = [
            dict(worker_id="worker", sampled_at=self.now, round=dict(id="old")),
            dict(worker_id="worker", sampled_at=self.now, round=dict(id="new", activity_id="native")),
        ]
        path.write_text("".join(json.dumps(v) + "\n" for v in rows))
        self.finish(1, rid="native")
        with patch("tauceti_worker.paths.HERE", Path(self.tmp.name)):
            a.prepare(now=self.now, import_history=True)
            a.prepare(now=self.now, import_history=True)
        s = a.cached()["summary"]
        self.assertEqual(sum(r["finished"] for r in s["rounds"]["total"].values()), 1)

    def test_history_cutoff_keeps_the_receipt_that_set_it(self):
        # Some SQLite versions keep 15 significant digits when converting REAL to TEXT;
        # these two timestamps then round up and down respectively.
        dead = dict(pid=999999999, hostname=__import__("socket").gethostname())
        for started in (1797286284.101649, 1797286284.101651):
            for scenario in ("together", "split", "interrupted"):
                with (
                    self.subTest(started=started, scenario=scenario),
                    tempfile.TemporaryDirectory() as root,
                    patch.dict(os.environ, {"TAUCETI_ACTIVITY_DIR": root}),
                ):
                    a.emit("round_started", key="first:start", at=started, round_id="first", **dead)
                    if scenario == "split":
                        a.prepare(now=started + 60)
                    if scenario != "interrupted":
                        a.emit(
                            "round_finished",
                            key="first",
                            at=started + 30,
                            round_id="first",
                            round_type="review",
                            outcome="completed",
                        )
                    # Cleanup runs on every refresh; the first record must survive each one.
                    for now in (started + 60, started + 120):
                        a.prepare(now=now)
                        s = a.cached()["summary"]
                        self.assertEqual(s["history_since"], started)
                        if scenario == "interrupted":
                            self.assertEqual((s["interrupted_unfinished"], s["running"]), (1, 0))
                        else:
                            self.assertEqual(s["rounds"]["total"]["review"]["finished"], 1)
                    with contextlib.closing(a._connect()) as db:
                        cutoff = db.execute("SELECT value FROM meta WHERE key='history_cutoff'").fetchone()[0]
                    # Stored exactly, independent of how this SQLite build formats a REAL.
                    self.assertEqual(cutoff, repr(started))

    def test_existing_history_cutoff_is_kept_as_stored(self):
        started = 1797286284.101649
        with contextlib.closing(a._connect()) as db, db:
            db.execute("INSERT INTO meta VALUES ('history_cutoff','1797286284.10165')")
        a.emit("round_started", key="first:start", at=started, round_id="first")
        self.finish(30, rid="later")
        a.prepare(now=self.now)
        with contextlib.closing(a._connect()) as db:
            self.assertEqual(
                db.execute("SELECT value FROM meta WHERE key='history_cutoff'").fetchone()[0], "1797286284.10165"
            )
            self.assertEqual([r[0] for r in db.execute("SELECT id FROM rounds")], ["later"])

    def test_history_cutoff_keeps_native_rounds_and_preserves_older_pr_identities(self):
        with contextlib.closing(a._connect()) as db, db:
            db.execute(
                "INSERT INTO rounds(id,worker,scope,kind,finished,outcome) VALUES ('resource:old','worker','machine','unknown',?,'unknown')",
                (self.now - 80,),
            )
            db.execute("INSERT INTO cursors VALUES ('/old/logs/worker/resources.jsonl',1,100)")
        with patch.object(a.time, "time", return_value=self.now - 60):
            a.emit("round_started", key="native:start", round_id="native")
        self.finish(30, rid="native")
        with patch.object(a.time, "time", return_value=self.now - 100):
            a.emit("pr_created", repository="org/repo", pr=7)
        with patch.object(a.time, "time", return_value=self.now - 10):
            a.emit("pr_created", repository="org/repo", pr=8)
        a.prepare(now=self.now)
        s = a.cached()["summary"]
        self.assertEqual(s["history_since"], self.now - 60)
        self.assertEqual(s["rounds"]["total"], {"review": dict(finished=1, failed=0, unknown=0)})
        self.assertEqual(s["pr_windows"]["total"]["authored"], 1)
        # Imported resource rounds remain excluded; older PR identities survive.
        with contextlib.closing(a._connect()) as db, db:
            db.execute("INSERT INTO rounds(id,kind) VALUES ('resource:replayed','unknown')")
            db.execute("INSERT INTO prs(repo,number,created) VALUES ('org/repo',9,?)", (self.now - 100,))
            db.execute("INSERT INTO prs(repo,number,created) VALUES ('org/repo',11,?)", (self.now - 1,))
            db.execute("UPDATE prs SET created=? WHERE number=11", (self.now - 100,))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cursors").fetchone()[0], 0)
            cutoff = db.execute("SELECT value FROM meta WHERE key='history_cutoff'").fetchone()[0]
        a.emit("round_finished", round_id="resource:pending", round_type="unknown", outcome="unknown")
        with patch.object(a.time, "time", return_value=self.now - 100):
            a.emit("pr_created", repository="org/repo", pr=10)
        a.prepare(now=self.now + 1, import_history=True)
        s = a.cached()["summary"]
        self.assertEqual(s["history_since"], self.now - 60)
        self.assertEqual(s["pr_windows"]["total"]["authored"], 1)
        with contextlib.closing(a._connect()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM rounds").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM prs").fetchone()[0], 5)
            self.assertEqual(db.execute("SELECT value FROM meta WHERE key='history_cutoff'").fetchone()[0], cutoff)

    def test_landing_window_migration_replays_discarded_prs_without_double_counting(self):
        receipt = dict(
            version=1,
            id="old-pr",
            kind="pr_created",
            repository="org/repo",
            pr=7,
            at=self.now - 100,
            worker="worker",
            group="machine",
        )
        journal = Path(os.environ["TAUCETI_FLEET_EVENTS"])
        journal.write_text(json.dumps(receipt) + "\n")
        self.finish(60)
        a.prepare(now=self.now)
        with contextlib.closing(a._connect()) as db, db:
            # Simulate a collector that consumed this receipt, then discarded
            # its PR because it was opened before local round recording began.
            db.execute("DELETE FROM prs")
            db.execute("DELETE FROM meta WHERE key='landing_window_schema'")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE id='old-pr'").fetchone()[0], 1)
        for _ in range(2):
            a.prepare(now=self.now + 1)
        with contextlib.closing(a._connect()) as db, db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM prs").fetchone()[0], 1)
            db.execute("UPDATE prs SET landed=?,head='h',state='CLOSED'", (self.now,))
            db.execute("INSERT INTO pr_loc VALUES ('org/repo',7,'h',77,0,?)", (self.now,))
            s = a._summary(db, self.now + 1)
        self.assertEqual(s["pr_windows"]["total"]["authored"], 0)
        self.assertEqual(s["costs"]["windows"]["24h"]["landed_loc_added"], 77)

    def test_observation_client_has_no_redirect_or_direct_api_fallback(self):
        import threading
        import urllib.error
        from http.server import BaseHTTPRequestHandler, HTTPServer

        calls = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                calls.append(self.path)
                self.send_response(302)
                self.send_header("Location", "https://api.github.com/repos/org/repo")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        token = Path(self.tmp.name) / "token"
        token.write_text("client")
        try:
            with self.assertRaises(urllib.error.HTTPError):
                a.observe(f"http://127.0.0.1:{server.server_port}", token, "org/repo", [7])
            self.assertEqual(calls, ["/v1/activity"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == "__main__":
    unittest.main()
