"""A review lease timeout on a native forge backs off that forge's reviews host-wide.

On 3 Dec 2026 Forgejo's Git service was overloaded by review leases: each timed-out lease sent the
worker straight to the next candidate, so a slow forge drew more lease attempts (decision 308).

Pinned here:

  1. The record: a 3 to 5 minute pause, doubling per timeout from a review launched after the
     previous pause ended, to a 15-minute cap. Timeouts from reviews already in flight change
     nothing. A review launched after the pause began that publishes clears it; one already running
     does not. Stale, future-dated and malformed records expire or read as "not paused".
  2. do_review: only the engine's "review source claim unavailable" exit 83 on a native forge starts
     the pause. Other exit-83 causes and GitHub reviews never do, and a published review clears it.
  3. A round on the paused forge skips its reviews before any claim read and still does other work;
     a GitHub round is unaffected.
  4. Decision 316: at most TAUCETI_FORGE_LEASE_SLOTS (default 4) lease attempts run at once per host,
     each holding its slot only until the engine reports its lease outcome, not for the review. When
     a pause ends exactly one worker probes; only its lease ends the pause, and its failure re-arms
     it. A slot or probe whose process exited, or that is older than HOLD_S, is free again. GitHub
     reviews never take a slot.
  5. Decision 378: reviews and branch leases share the slots but each kind has its own pause and
     probe. A review lease timeout holds only reviews and a branch lease timeout only branch work,
     and a slots file written before the split still reads its probe as the reviews' probe.

Exit 0 = all assertions hold; 1 = a mismatch.
"""

from __future__ import annotations

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import json
import os
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))
from fixtures.review_runtime_stub import install_runtime_stub

install_runtime_stub()

from tauceti_worker import forge_lease_backoff as backoff  # noqa: E402
from tauceti_worker import work_units as wu  # noqa: E402
from tauceti_worker.config import ClaimCollision, NoProgress, ReviewSourceUnavailable  # noqa: E402

HEAD = "a" * 40
FORGE = "git.example.org"
SOURCE = types.SimpleNamespace(repository=types.SimpleNamespace(forge=types.SimpleNamespace(url=f"https://{FORGE}")))
CLAIM_LINE = (
    "tauceti-review: preparation unavailable before inference: review source claim unavailable before inference\n"
)
OTHER_LINE = "tauceti-review: preparation unavailable before inference: PR metadata unavailable (URLError)\n"
LEASED_LINE = "reviewers (after de-contention): claude\n"
PEER_LINE = "PR #42 @ aaaaaaaaaaaa: Git claim held by another reviewer \u2014 skipping.\n"


def dead_pid() -> int:
    child = subprocess.Popen(["true"])
    child.wait()
    return child.pid


def end_pause(forge=FORGE, kind=backoff.REVIEW):
    """Move the pause's end into the past, as if it had run out, keeping its interval."""
    path = backoff._path(forge, kind)
    record = json.loads(path.read_text())
    now = time.time()
    record.update(since=now - 10, until=now - 1)
    path.write_text(json.dumps(record))


class Counters:
    def __init__(self):
        self.v = {}

    def read(self, k):
        return self.v.get(k, 0)

    def write(self, k, n):
        self.v[k] = n


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = patch.dict(os.environ, {"TAUCETI_BUDGET_DIR": str(self.root / "budget")})
        env.start()
        self.addCleanup(env.stop)

    def native(self, source=SOURCE):
        return patch("tauceti_worker.worker_sources.current", return_value=source)


class Record(Base):
    def test_a_timeout_pauses_for_three_to_five_minutes(self):
        now = 10_000.0
        self.assertEqual(backoff.remaining(FORGE, now=now), 0)
        pause = backoff.failed(FORGE, now - 30, now=now)
        self.assertTrue(180 <= pause <= 300, pause)
        self.assertAlmostEqual(backoff.remaining(FORGE, now=now), pause)
        self.assertEqual(backoff.remaining("github.com", now=now), 0, "other forges are not paused")
        self.assertEqual(backoff.remaining(FORGE, now=now + pause + 1), 0, "the pause ends by itself")

    def test_in_flight_timeouts_change_nothing_and_later_ones_double_to_the_cap(self):
        now = 10_000.0
        backoff.failed(FORGE, now - 30, now=now)
        first = json.loads(backoff._path(FORGE).read_text())
        # Peers that were already waiting on their leases when the pause began.
        for late in (5, 20, 40):
            backoff.failed(FORGE, now - 30 + late, now=now + late)
        self.assertEqual(json.loads(backoff._path(FORGE).read_text()), first)
        intervals = []
        for _ in range(5):
            now = json.loads(backoff._path(FORGE).read_text())["until"] + 1
            pause = backoff.failed(FORGE, now, now=now + 30)
            record = json.loads(backoff._path(FORGE).read_text())
            intervals.append(record["interval"])
            self.assertLessEqual(pause, backoff.CAP_S)
        self.assertEqual(intervals, [480, 900, 900, 900, 900])

    def test_a_success_launched_after_the_pause_began_resets_it(self):
        now = 10_000.0
        backoff.failed(FORGE, now - 30, now=now)
        # Already running before the pause: proves nothing about the forge now.
        backoff.succeeded(FORGE, now - 600, now=now + 10)
        self.assertGreater(backoff.remaining(FORGE, now=now + 10), 0)
        backoff.succeeded(FORGE, now + 5, now=now + 60)
        self.assertEqual(backoff.remaining(FORGE, now=now + 60), 0)
        # A timeout from a review launched before that success, reported after it, changes nothing.
        backoff.failed(FORGE, now - 20, now=now + 61)
        backoff.failed(FORGE, now + 40, now=now + 70)
        self.assertEqual(backoff.remaining(FORGE, now=now + 70), 0)
        # The next timeout starts at the base again.
        backoff.failed(FORGE, now + 100, now=now + 120)
        self.assertEqual(json.loads(backoff._path(FORGE).read_text())["interval"], backoff.BASE_S)

    def test_an_old_pause_is_forgotten_so_the_next_timeout_starts_at_the_base(self):
        now = 10_000.0
        path = backoff._path(FORGE)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"since": now - 3000, "until": now - backoff.FORGET_S - 1, "interval": 900}))
        self.assertEqual(backoff.remaining(FORGE, now=now), 0)
        backoff.failed(FORGE, now - 30, now=now)
        self.assertEqual(json.loads(path.read_text())["interval"], backoff.BASE_S)

    def test_stale_future_and_malformed_records_never_hold_reviews(self):
        now = 10_000.0
        path = backoff._path(FORGE)
        path.parent.mkdir(parents=True)
        for content in (
            json.dumps({"since": now, "until": now + 86_400, "interval": 900}),  # a clock step or corruption
            json.dumps({"since": now + 3600, "until": now + 300, "interval": 240}),
            json.dumps({"since": now, "until": "later", "interval": 240}),
            json.dumps({"since": now, "until": True, "interval": 240}),
            '{"since": 10000, "until": NaN, "interval": 240}',
            '{"since": 10000, "until": 10240, "interval": NaN}',
            '{"since": -Infinity, "until": 10240, "interval": 240}',
            json.dumps({"since": now, "until": now + 240, "interval": -1}),
            json.dumps({"since": now, "until": now + 240, "interval": 100_000}),
            json.dumps([1, 2]),
            "not json",
        ):
            with self.subTest(content=content):
                path.write_text(content)
                self.assertEqual(backoff.remaining(FORGE, now=now), 0)
                # A timeout replaces it with an ordinary pause.
                pause = backoff.failed(FORGE, now, now=now)
                self.assertTrue(180 <= pause <= 300, pause)
                path.write_text(content)
                backoff.succeeded(FORGE, now, now=now)
                self.assertFalse(path.exists())

    def test_an_unwritable_record_never_stops_work(self):
        (self.root / "budget").write_text("not a directory")
        self.assertEqual(backoff.failed(FORGE, 0), 0)
        self.assertEqual(backoff.remaining(FORGE), 0)
        backoff.succeeded(FORGE, 0)

    def test_only_the_claim_line_counts(self):
        log = self.root / "review.log"
        self.assertFalse(backoff.claim_unavailable(log), "a missing log is not a claim failure")
        log.write_text("x" * 200_000 + CLAIM_LINE)
        self.assertTrue(backoff.claim_unavailable(log))
        log.write_text(OTHER_LINE)
        self.assertFalse(backoff.claim_unavailable(log))


class ReviewOutcomes(Base):
    def worker(self):
        state = self.root / "w1"
        (state / "store").mkdir(parents=True, exist_ok=True)
        return types.SimpleNamespace(
            cfg=types.SimpleNamespace(state=state, logdir=state, wid="w1", store_dir=state / "store"),
            counters=Counters(),
            rs=types.SimpleNamespace(bust=lambda pr: None, review_rounds=lambda pr, c: 0),
            gh=types.SimpleNamespace(repo="TauCetiProject/TauCeti"),
        )

    engine_runs = 0

    def review(self, w, rc, output="", during=None):
        c = types.SimpleNamespace(pr=42, head=HEAD, contest=None, contest_reply_id=None)
        self.engine_runs = 0

        def engine(_argv, logf, *_args, **_kwargs):
            self.engine_runs += 1
            with open(logf, "a") as log_file:  # run_to_logfile appends, as reviews in one second share it
                log_file.write("PR #42 head: aaaaaaaaaaaa\n" + output)
            if during:
                during()
            return rc

        with (
            patch.object(wu, "run_to_logfile", side_effect=engine),
            patch.object(wu, "_sync_review_outbox", return_value=0),
            patch.object(wu, "me", return_value="tester"),
        ):
            return wu.do_review(w, types.SimpleNamespace(), c, types.SimpleNamespace(work_model="claude"), False)

    def test_a_native_lease_timeout_starts_the_pause_and_a_published_review_clears_it(self):
        w = self.worker()
        with self.native():
            with self.assertRaises(ReviewSourceUnavailable):
                self.review(w, wu.REVIEW_PREPARATION_WAIT_EXIT, OTHER_LINE)
            self.assertEqual(backoff.remaining(FORGE), 0, "other exit-83 causes are not lease timeouts")
            with self.assertRaises(ReviewSourceUnavailable):
                self.review(w, wu.REVIEW_PREPARATION_WAIT_EXIT, CLAIM_LINE)
            self.assertGreater(backoff.remaining(FORGE), 170)
            self.assertEqual(w.counters.read("review-err-42"), 0, "not charged to the PR")
            # A review reaching the engine during the pause (its selection raced the timeout) waits.
            self.assertIsNone(self.review(w, 0, LEASED_LINE))
            self.assertTrue(w.review_lease_deferred)
            self.assertEqual(self.engine_runs, 0)
            end_pause()
            self.assertEqual(self.review(w, 0, LEASED_LINE), 0)
            self.assertEqual(backoff.remaining(FORGE), 0)
            self.assertEqual(json.loads(backoff._path(FORGE).read_text())["interval"], 0)

    def test_github_reviews_never_start_the_pause(self):
        w = self.worker()
        with self.native(None):
            with self.assertRaises(ReviewSourceUnavailable):
                self.review(w, wu.REVIEW_PREPARATION_WAIT_EXIT, CLAIM_LINE)
        self.assertFalse((self.root / "budget" / "forge-lease-backoff").exists())

    def test_the_slot_is_freed_once_the_lease_is_taken_not_when_the_review_ends(self):
        w = self.worker()
        seen = []

        def during():
            # The engine has printed its lease line and is now reviewing; the watcher frees the slot.
            deadline = time.time() + 5
            while backoff._holders(FORGE, time.time()) and time.time() < deadline:
                time.sleep(0.05)
            seen.append(len(backoff._holders(FORGE, time.time())))

        with self.native():
            self.assertEqual(self.review(w, 0, LEASED_LINE, during=during), 0)
        self.assertEqual(seen, [0], "the review held its slot after the lease was taken")

    def test_a_failed_lease_frees_the_slot_and_pauses(self):
        w = self.worker()
        seen = []

        def during():
            # Settlement publishes the pause and releases the slot with separate writes.
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and (
                backoff.remaining(FORGE) == 0 or backoff._holders(FORGE, time.time())
            ):
                time.sleep(0.05)
            seen.append((len(backoff._holders(FORGE, time.time())), backoff.remaining(FORGE) > 170))

        with self.native(), self.assertRaises(ReviewSourceUnavailable):
            self.review(w, wu.REVIEW_PREPARATION_WAIT_EXIT, CLAIM_LINE, during=during)
        self.assertEqual(seen, [(0, True)], "the pause starts when the engine reports it, not at its exit")

    def test_an_engine_exit_never_replays_a_lease_failure_its_ticket_settled(self):
        # The probe's pause write fails, so its failure is dropped; a newer probe then takes its
        # lease and ends the pause before the engine exits. The exit must not start a fresh pause.
        w = self.worker()
        backoff.failed(FORGE, time.time() - 1)
        end_pause()
        real = backoff.atomic_json
        broken = [True]

        def flaky(path, value, **kwargs):
            if path == backoff._path(FORGE) and value.get("interval") and broken[0]:
                broken[0] = False
                raise OSError("read-only")
            return real(path, value, **kwargs)

        def during():
            deadline = time.time() + 5
            while backoff._holders(FORGE, time.time()) and time.time() < deadline:
                time.sleep(0.05)
            probe = backoff.admit(FORGE)[0]
            self.assertTrue(probe and probe.probe, "the dropped failure left the pause to probe")
            probe.settle("leased")

        with (
            self.native(),
            patch.object(backoff, "atomic_json", side_effect=flaky),
            self.assertRaises(ReviewSourceUnavailable),
        ):
            self.review(w, wu.REVIEW_PREPARATION_WAIT_EXIT, CLAIM_LINE, during=during)
        self.assertFalse(broken[0], "the probe's pause write failed")
        self.assertEqual(backoff.remaining(FORGE), 0, "the newer lease's success stands")
        self.assertEqual(json.loads(backoff._path(FORGE).read_text())["interval"], 0)

    def test_an_engine_exit_records_a_failure_its_ticket_never_saw(self):
        # The watcher could not read the lease line (a transient read error, say) and settled the
        # ticket without an outcome: the exit, which does read it, records the failure.
        w = self.worker()
        with (
            self.native(),
            patch.object(backoff, "lease_outcome", return_value=None),
            self.assertRaises(ReviewSourceUnavailable),
        ):
            self.review(w, wu.REVIEW_PREPARATION_WAIT_EXIT, CLAIM_LINE)
        self.assertGreater(backoff.remaining(FORGE), 170)

    def test_a_review_waits_while_every_slot_is_busy(self):
        w = self.worker()
        tickets = [backoff.admit(FORGE)[0] for _ in range(backoff.SLOTS)]
        self.assertTrue(all(tickets))
        with self.native():
            self.assertIsNone(self.review(w, 0, LEASED_LINE))
            self.assertTrue(w.review_lease_deferred)
            self.assertEqual(self.engine_runs, 0, "no lease attempt beyond the limit")
            tickets[0].settle("none")
            self.assertEqual(self.review(w, 0, LEASED_LINE), 0)
            self.assertEqual(self.engine_runs, 1)

    def test_github_reviews_take_no_slot(self):
        w = self.worker()
        for _ in range(backoff.SLOTS):
            backoff.admit(FORGE)
        backoff.failed(FORGE, time.time())
        with self.native(None):
            self.assertEqual(self.review(w, 0, LEASED_LINE), 0)
        self.assertEqual(self.engine_runs, 1)
        self.assertEqual(len(backoff._holders(FORGE, time.time())), backoff.SLOTS)


class Slots(Base):
    def test_at_most_the_limit_of_lease_attempts_run_at_once(self):
        now = 10_000.0
        with patch("os.getpid", return_value=os.getpid()):
            tickets = [backoff.admit(FORGE, now=now)[0] for _ in range(4)]
        self.assertTrue(all(tickets) and not any(t.probe for t in tickets))
        self.assertEqual(
            backoff.blocked(FORGE, now=now), f"{FORGE} leases: 4 attempts in flight on this host (limit 4)"
        )
        ticket, why = backoff.admit(FORGE, now=now)
        self.assertIsNone(ticket)
        self.assertIn("limit 4", why)
        self.assertEqual(backoff.blocked("other.example.org", now=now), "", "each forge has its own slots")
        tickets[0].settle("leased", now=now + 5)
        tickets[0].settle("leased", now=now + 5)  # settling twice frees one slot only
        self.assertEqual(backoff.blocked(FORGE, now=now + 5), "")
        self.assertIsNotNone(backoff.admit(FORGE, now=now + 5)[0])
        self.assertIsNone(backoff.admit(FORGE, now=now + 5)[0])

    def test_the_limit_follows_the_environment(self):
        for value, limit in (("2", 2), ("10", 10), ("0", 4), ("-3", 4), ("many", 4), ("", 4)):
            with self.subTest(value=value), patch.dict(os.environ, {backoff.SLOTS_ENV: value}):
                self.assertEqual(backoff.slot_limit(), limit)
        with patch.dict(os.environ, {backoff.SLOTS_ENV: "1"}):
            self.assertIsNotNone(backoff.admit(FORGE)[0])
            self.assertIsNone(backoff.admit(FORGE)[0])

    def test_a_slot_whose_process_exited_or_that_is_too_old_is_free(self):
        now = time.time()
        path = backoff._slots_path(FORGE)
        path.parent.mkdir(parents=True)
        live = {"token": "live", "pid": os.getpid(), "at": now}
        for holders, busy in (
            ([live] * 4, 4),
            ([{**live, "token": f"d{i}", "pid": dead_pid()} for i in range(4)], 0),
            ([{**live, "token": f"o{i}", "at": now - backoff.HOLD_S - 1} for i in range(4)], 0),
            ([{**live, "token": f"f{i}", "at": now + 3600} for i in range(4)], 0),
            ([{"token": 1}, "x", None, {**live, "pid": "1"}], 0),
        ):
            with self.subTest(holders=holders):
                path.write_text(json.dumps({"holders": holders}))
                self.assertEqual(len(backoff._holders(FORGE, now)), busy)
                ticket, why = backoff.admit(FORGE, now=now)
                self.assertEqual(ticket is None, busy == 4, why)
        path.write_text("not json")
        self.assertIsNotNone(backoff.admit(FORGE, now=now)[0])

    def test_unusable_records_never_stop_work(self):
        (self.root / "budget").write_text("not a directory")
        self.assertEqual(backoff.admit(FORGE), (None, ""))
        self.assertEqual(backoff.blocked(FORGE), "")


class Probe(Base):
    def test_one_worker_probes_when_a_pause_ends_and_its_failure_re_arms_it(self):
        now = 10_000.0
        backoff.failed(FORGE, now - 30, now=now)
        until = json.loads(backoff._path(FORGE).read_text())["until"]
        self.assertIsNone(backoff.admit(FORGE, now=until - 1)[0], "the pause holds")
        probe, why = backoff.admit(FORGE, now=until + 1)
        self.assertTrue(probe and probe.probe, why)
        # Everyone else waits for the probe, even with free slots.
        self.assertIn("probing", backoff.blocked(FORGE, now=until + 2))
        ticket, why = backoff.admit(FORGE, now=until + 2)
        self.assertIsNone(ticket)
        self.assertIn("probing", why)
        pause = probe.settle("failed", now=until + 30)
        record = json.loads(backoff._path(FORGE).read_text())
        self.assertEqual(record["interval"], 2 * backoff.BASE_S, "a failed probe doubles the pause")
        self.assertNotIn("probe", json.loads(backoff._slots_path(FORGE).read_text()))
        self.assertGreater(pause, 300)
        self.assertIsNone(backoff.admit(FORGE, now=until + 31)[0])
        # The next probe takes its lease: the pause ends for every worker.
        until = record["until"]
        probe = backoff.admit(FORGE, now=until + 1)[0]
        self.assertTrue(probe.probe)
        probe.settle("leased", now=until + 10)
        record = json.loads(backoff._path(FORGE).read_text())
        self.assertEqual((record["interval"], record["until"]), (0, until), "ended, keeping its cutoff")
        tickets = [backoff.admit(FORGE, now=until + 11)[0] for _ in range(4)]
        self.assertTrue(all(tickets) and not any(t.probe for t in tickets))
        # A failure after that starts again at the base.
        tickets[0].settle("failed", now=until + 40)
        self.assertEqual(json.loads(backoff._path(FORGE).read_text())["interval"], backoff.BASE_S)

    def test_a_probe_without_a_lease_outcome_hands_the_probe_on(self):
        now = 10_000.0
        backoff.failed(FORGE, now - 30, now=now)
        until = json.loads(backoff._path(FORGE).read_text())["until"]
        first = backoff.admit(FORGE, now=until + 1)[0]
        self.assertTrue(first.probe)
        first.settle("none", now=until + 5)  # a peer held the head's lease, say
        record = json.loads(backoff._path(FORGE).read_text())
        self.assertNotIn("probe", json.loads(backoff._slots_path(FORGE).read_text()))
        self.assertGreater(record["interval"], 0, "the pause is not over until a probe leases")
        second = backoff.admit(FORGE, now=until + 6)[0]
        self.assertTrue(second.probe)

    def test_a_probe_whose_process_exited_or_that_is_too_old_lets_another_probe(self):
        now = time.time()
        backoff.failed(FORGE, now - 600, now=now - 500)
        path = backoff._path(FORGE)
        record = json.loads(path.read_text())
        record.update(until=now - 1)
        path.write_text(json.dumps(record))
        slots = backoff._slots_path(FORGE)
        for probe in (
            {"token": "gone", "pid": dead_pid(), "at": now - 5},
            {"token": "old", "pid": os.getpid(), "at": now - backoff.HOLD_S - 1},
        ):
            with self.subTest(probe=probe["token"]):
                slots.write_text(json.dumps({"holders": [probe], "probe": probe}))
                self.assertEqual(backoff.blocked(FORGE, now=now), "")
                ticket = backoff.admit(FORGE, now=now)[0]
                self.assertTrue(ticket and ticket.probe)
        live = {"token": "live", "pid": os.getpid(), "at": now - 5}
        slots.write_text(json.dumps({"holders": [live], "probe": live}))
        self.assertIsNone(backoff.admit(FORGE, now=now)[0])

    def test_a_settlement_that_could_not_be_written_is_retried(self):
        now = 10_000.0
        backoff.failed(FORGE, now - 30, now=now)
        until = json.loads(backoff._path(FORGE).read_text())["until"]
        probe = backoff.admit(FORGE, now=until + 1)[0]
        real = backoff.atomic_json
        calls = []

        def flaky(path, value, **kwargs):
            calls.append(path.name)
            if path.name.endswith(".slots.json") and len(calls) == 2:
                raise OSError("disk full")
            return real(path, value, **kwargs)

        with patch.object(backoff, "atomic_json", side_effect=flaky):
            probe.settle("leased", now=until + 5)
            self.assertEqual(json.loads(backoff._path(FORGE).read_text())["interval"], 0, "the outcome stands")
            self.assertEqual(len(backoff._slots(FORGE, until + 6)[0]), 1, "the slot write failed")
            probe.settle("none", now=until + 7)  # the watcher's exit retries; the first outcome already stands
        self.assertEqual(json.loads(backoff._path(FORGE).read_text())["interval"], 0)
        self.assertEqual(backoff.blocked(FORGE, now=until + 8), "")
        self.assertEqual(backoff._slots(FORGE, until + 8), ([], None))

    def test_concurrent_processes_get_at_most_the_limit(self):
        script = (
            "import sys, time; sys.path.insert(0, sys.argv[1]);"
            "from tauceti_worker import forge_lease_backoff as b;"
            "t, why = b.admit(sys.argv[2]); print('admitted' if t else 'refused', flush=True); time.sleep(3)"
        )
        children = [
            subprocess.Popen(
                [sys.executable, "-c", script, str(REPO), FORGE], stdout=subprocess.PIPE, text=True, env=os.environ
            )
            for _ in range(10)
        ]
        results = [child.communicate(timeout=60)[0].strip() for child in children]
        self.assertEqual(sorted(results), ["admitted"] * backoff.SLOTS + ["refused"] * (10 - backoff.SLOTS))
        # Every child has exited, so its slot is free again.
        self.assertEqual(backoff._holders(FORGE, time.time()), [])
        self.assertEqual(len(json.loads(backoff._slots_path(FORGE).read_text())["holders"]), backoff.SLOTS)

    def test_lease_outcomes_from_engine_output(self):
        self.assertEqual(backoff.lease_outcome("x\n" + LEASED_LINE), "leased")
        self.assertEqual(backoff.lease_outcome(CLAIM_LINE), "failed")
        self.assertEqual(backoff.lease_outcome(PEER_LINE), "none")
        self.assertIsNone(backoff.lease_outcome("PR #42 head: aaaaaaaaaaaa\n" + OTHER_LINE))


class RoundSelection(Base):
    def round(
        self,
        candidates,
        source=SOURCE,
        perform=None,
        deferred=False,
        on_activate=None,
        affinity=False,
        review_first=True,
        closing=False,
        failed_branch_leases=None,
    ):
        from tauceti_worker.survey import Candidate, Survey
        from tauceti_worker.work_units import RoundOpts, run_round

        prepared = Survey(worker_id="w1", roadmap_only="auto")
        prepared._round_scope = (True, False)
        for stage, pr in candidates:
            prepared.kind(stage).actionable = [Candidate(pr, HEAD)]
        if closing:
            # An owned PR at the review-error cap: its "review" closes it under a branch lease.
            prepared.reviewable.actionable[0].close_at_review_cap = True
        if affinity:
            # A re-review inside its previous reviewer's first-refusal window.
            prepared.reviewable.actionable[0].preferred_reviewer = "elsewhere"
            prepared.reviewable.actionable[0].ready_at = int(time.time())
            prepared.source_actor = types.SimpleNamespace(qualified_id=f"{FORGE}/users/3")
        cfg = types.SimpleNamespace(wid="w1", sbcache=self.root / "sb", store_dir=self.root / "review", state=self.root)
        w = types.SimpleNamespace(
            cfg=cfg,
            gh=types.SimpleNamespace(repo="org/repo"),
            claims=types.SimpleNamespace(),
            rs=None,
            counters=Counters(),
        )
        self.activations = []
        if deferred:
            # multi_source.deferred_activation: the source is current only once a candidate needs it.
            def ensure():
                if self.activations:
                    return False
                self.activations.append(1)
                if on_activate:
                    on_activate()
                return True

            w.source_activation = types.SimpleNamespace(source=source, ensure=ensure)
        opts = RoundOpts(
            only=["rebase", "review"], agent="claude", work_model="claude", sandbox_host=True, dry_run=False
        )
        if failed_branch_leases is not None:
            opts.failed_branch_leases = failed_branch_leases  # shared, as multi_source's tier copies share it
        calls = []
        claim_reads = self.claim_reads = []

        def performed(stage, _w, _sv, candidate, _opts):
            calls.append((stage, candidate.pr))
            return 0

        current = patch(
            "tauceti_worker.worker_sources.current", side_effect=lambda: source if self.activations else None
        )
        with (
            current if deferred else self.native(source),
            patch.object(wu, "dispatch", side_effect=perform or performed),
            patch.object(wu, "_branch_claimed_elsewhere", return_value=False),
            patch.object(wu, "_review_claimed_elsewhere", side_effect=lambda *_: claim_reads.append(1) and False),
            patch.object(wu, "throttle_review"),
            patch.object(wu, "mirror_creds"),
            patch.object(wu, "roadmap_only", return_value=None),
            patch("tauceti_worker.umbrellas.read_umbrella", return_value=None),
            patch("tauceti_worker.survey.me", return_value="science"),
            patch.object(wu, "spread_candidates", side_effect=lambda cs: cs),
            patch.object(wu, "age_spread", side_effect=lambda cs: cs),
            patch.dict(
                os.environ,
                {
                    "TAUCETI_REVIEW_FIRST": "1" if review_first else "0",
                    "TAUCETI_ROADMAP_SKIP": "",
                    "TAUCETI_NEW_PR_FORGE": "none",
                },
            ),
        ):
            try:
                result = run_round(w, opts, prepared_survey=prepared)
            except NoProgress as error:
                result = error
        return result, calls

    def pause_both(self):
        backoff.failed(FORGE, time.time(), backoff.REVIEW)
        backoff.failed(FORGE, time.time(), backoff.BRANCH)

    def test_a_paused_forge_skips_its_reviews_and_branch_work_but_not_githubs(self):
        self.pause_both()
        result, calls = self.round([("review", 10), ("rebase", 20)])
        self.assertIsInstance(result, ClaimCollision, "the loop keeps its short collision naps")
        self.assertEqual(calls, [], "neither a review nor a branch lease is tried on the paused forge")
        self.assertEqual(self.claim_reads, [], "a paused review costs no claim read on the forge")
        # GitHub reviews and branch work are unaffected.
        result, calls = self.round([("review", 10), ("rebase", 20)], source=None)
        self.assertEqual((result, calls), (0, [("review", 10)]))
        result, calls = self.round([("rebase", 20)], source=None)
        self.assertEqual((result, calls), (0, [("rebase", 20)]))
        # Once the pauses have expired, the forge's reviews and branch work run again.
        backoff._path(FORGE).unlink()
        backoff._path(FORGE, backoff.BRANCH).unlink()
        result, calls = self.round([("review", 10), ("rebase", 20)])
        self.assertEqual((result, calls), (0, [("review", 10)]))
        result, calls = self.round([("rebase", 20)])
        self.assertEqual((result, calls), (0, [("rebase", 20)]))

    def test_a_paused_forge_is_never_activated(self):
        # Activating a native source reads its binding and live profile from the forge. The host's
        # workers start their rounds together, so a round its pause turns down must not activate.
        self.pause_both()
        for affinity in (False, True):
            result, calls = self.round([("review", 10), ("rebase", 20)], deferred=True, affinity=affinity)
            self.assertIsInstance(result, ClaimCollision)
            self.assertEqual((calls, self.claim_reads, self.activations), ([], [], []))
        backoff._path(FORGE).unlink()
        backoff._path(FORGE, backoff.BRANCH).unlink()
        result, calls = self.round([("review", 10), ("rebase", 20)], deferred=True)
        self.assertEqual((result, calls), (0, [("review", 10)]))
        self.assertEqual(len(self.claim_reads), 1, "the claim read runs on the activated source")
        self.assertTrue(self.activations, "a candidate that might be taken activates the source first")

    def test_a_pause_that_begins_while_the_source_activates_still_holds(self):
        result, calls = self.round([("review", 10), ("rebase", 20)], deferred=True, on_activate=self.pause_both)
        self.assertIsInstance(result, ClaimCollision)
        self.assertEqual((calls, self.claim_reads, self.activations), ([], [], [1]))

    def test_a_review_pause_holds_only_reviews_and_a_branch_pause_only_branch_work(self):
        backoff.failed(FORGE, time.time(), backoff.REVIEW)
        result, calls = self.round([("review", 10), ("rebase", 20)])
        self.assertEqual((result, calls), (0, [("rebase", 20)]), "fixes and rebases go on under a review pause")
        self.assertEqual(self.claim_reads, [])
        backoff._path(FORGE).unlink()
        backoff.failed(FORGE, time.time(), backoff.BRANCH)
        result, calls = self.round([("rebase", 20)])
        self.assertIsInstance(result, ClaimCollision)
        self.assertEqual(calls, [])
        result, calls = self.round([("review", 10), ("rebase", 20)])
        self.assertEqual((result, calls), (0, [("review", 10)]), "reviews go on under a branch pause")

    def test_a_branch_lease_timeout_goes_on_to_the_forges_reviews(self):
        from tauceti_worker.config import BranchLeaseUnavailable

        def perform(stage, _w, _sv, candidate, _opts):
            calls.append((stage, candidate.pr))
            if stage == "rebase":
                raise BranchLeaseUnavailable("Forgejo branch claim unavailable before starting repair")
            return 0

        calls = []
        result, _ = self.round([("rebase", 20), ("review", 10)], perform=perform, review_first=False)
        self.assertEqual(calls[0], ("rebase", 20), "the rebase comes first in this round")
        self.assertEqual((result, calls), (0, [("rebase", 20), ("review", 10)]), "the review still runs")
        # Without a review to go on to, the round is a collision (a short nap), not a source outage.
        calls = []
        result, _ = self.round([("rebase", 20)], perform=perform)
        self.assertIsInstance(result, ClaimCollision)

    def test_a_branch_lease_failure_holds_branch_work_in_the_rounds_later_tiers(self):
        from tauceti_worker.config import BranchLeaseUnavailable

        def perform(stage, _w, _sv, candidate, _opts):
            calls.append((stage, candidate.pr))
            if stage == "rebase":
                # No pause is recorded: the host's record could not be written, say.
                raise BranchLeaseUnavailable("Forgejo branch claim unavailable before starting repair")
            return 0

        failed, calls = set(), []
        result, _ = self.round([("rebase", 20)], perform=perform, failed_branch_leases=failed)
        self.assertIsInstance(result, ClaimCollision)
        self.assertEqual((calls, failed), ([("rebase", 20)], {FORGE}))
        self.assertEqual(backoff.remaining(FORGE, backoff.BRANCH), 0, "no pause was recorded")
        calls = []
        result, _ = self.round(
            [("rebase", 21), ("review", 10)], perform=perform, review_first=False, failed_branch_leases=failed
        )
        self.assertEqual((result, calls), (0, [("review", 10)]), "a later tier skips branch work, not reviews")

    def test_a_review_cap_closure_heeds_the_prs_branch_hint(self):
        from tauceti_worker import peer_claims

        shared = patch.dict(os.environ, {"TAUCETI_GITHUB_SHARED_DIR": str(self.root / "shared")})
        shared.start()
        self.addCleanup(shared.stop)
        peer_claims.note("org/repo", "branch", 10, HEAD)  # a branch lease on #10 timed out on this host
        result, calls = self.round([("review", 10)], closing=True)
        self.assertIsInstance(result, ClaimCollision)
        self.assertEqual(calls, [], "the closure would take the same branch lease")
        result, calls = self.round([("review", 10)])
        self.assertEqual((result, calls), (0, [("review", 10)]), "an ordinary review takes a review lease")

    def test_a_review_cap_closure_follows_the_branch_pause_not_the_review_pause(self):
        backoff.failed(FORGE, time.time(), backoff.REVIEW)
        result, calls = self.round([("review", 10)], closing=True)
        self.assertEqual((result, calls), (0, [("review", 10)]), "a review pause leaves closures alone")
        backoff._path(FORGE).unlink()
        backoff.failed(FORGE, time.time(), backoff.BRANCH)
        result, calls = self.round([("review", 10)], closing=True)
        self.assertIsInstance(result, ClaimCollision)
        self.assertEqual(calls, [], "a branch pause holds the closure's branch lease")
        result, calls = self.round([("review", 10)])
        self.assertEqual((result, calls), (0, [("review", 10)]), "while ordinary reviews run")

    def test_busy_lease_slots_skip_forge_reviews_and_branch_work_but_not_githubs(self):
        tickets = [backoff.admit(FORGE)[0] for _ in range(backoff.SLOTS)]
        result, calls = self.round([("review", 10), ("rebase", 20)])
        self.assertIsInstance(result, ClaimCollision)
        self.assertEqual(calls, [])
        result, calls = self.round([("review", 10), ("rebase", 20)], source=None)
        self.assertEqual((result, calls), (0, [("review", 10)]))
        tickets[0].settle("leased")
        result, calls = self.round([("rebase", 20)])
        self.assertEqual((result, calls), (0, [("rebase", 20)]))

    def test_a_review_deferred_at_admission_counts_as_a_collision(self):
        def deferred(_stage, w, _sv, _candidate, _opts):
            w.review_lease_deferred = True
            return None

        result, calls = self.round([("review", 10)], perform=deferred)
        self.assertIsInstance(result, ClaimCollision, "the loop keeps its short collision naps")

    def test_a_branch_lease_deferred_at_admission_counts_as_a_collision(self):
        def deferred(_stage, w, _sv, _candidate, _opts):
            w.claims.lease_deferrals = getattr(w.claims, "lease_deferrals", 0) + 1
            return None

        result, calls = self.round([("rebase", 20)], perform=deferred)
        self.assertIsInstance(result, ClaimCollision, "the loop keeps its short collision naps")


class BranchLeases(Base):
    """Decision 317: a Forgejo branch lease takes a host lease slot only while it is acquired, waits
    out the host's pause, starts or doubles it when it times out, and ends it when it succeeds. A
    lease that times out also leaves the host's peer hint, so peers skip the PR without trying."""

    PR = 77

    def setUp(self):
        super().setUp()
        shared = patch.dict(os.environ, {"TAUCETI_GITHUB_SHARED_DIR": str(self.root / "shared")})
        shared.start()
        self.addCleanup(shared.stop)
        self.attempts = []
        self.outcomes = []

    def claims(self):
        from tauceti_worker.source_claims import SourceClaims

        source = types.SimpleNamespace(
            repository=types.SimpleNamespace(
                forge=types.SimpleNamespace(url=f"https://{FORGE}"), key=f"{FORGE}/org/repo"
            ),
            repo="org/repo",
            live_pull=lambda _pr: {
                "head": {"sha": HEAD, "repo": {"id": 9, "full_name": "org/repo"}},
                "user": {"id": 3},
            },
            authenticated_actor=lambda: types.SimpleNamespace(principal=types.SimpleNamespace(native_id="3")),
        )
        self.cleanups = []
        claims = SourceClaims(
            types.SimpleNamespace(wid="w1", state=self.root),
            types.SimpleNamespace(add_cleanup=self.cleanups.append),
            source,
        )
        return claims, source

    def begin(self, outcome):
        """begin_branch_work with a lease whose acquire returns (or raises) `outcome`."""
        claims, source = self.claims()
        test = self

        class Lease:
            def acquire(self):
                test.attempts.append(len(backoff._holders(FORGE, time.time())))
                if isinstance(outcome, BaseException):
                    raise outcome
                return outcome

            def release(self):
                pass

        repository = types.SimpleNamespace(name="org/repo", clone_url=f"https://{FORGE}/org/repo.git")
        with (
            patch("tauceti_worker.source_claims.lease", return_value=Lease()),
            patch("tauceti_tools.forge.RepositoryRef", return_value=repository),
            patch.object(type(claims), "start_heartbeat"),
            patch.dict(os.environ, {}),
        ):
            try:
                self.outcomes.append(claims.begin_branch_work(self.PR, HEAD, "feature", "org", "repo"))
            except Exception as error:  # noqa: BLE001 - the outcome under test
                self.outcomes.append(error)
        return claims, source

    def hinted(self, source, stage="fix"):
        from tauceti_worker import peer_claims

        return peer_claims.hinted(peer_claims.scope_of(source), stage, self.PR, HEAD)

    def test_a_lease_holds_a_slot_only_while_it_is_acquired(self):
        claims, source = self.begin(0)
        self.assertEqual(self.outcomes, [True])
        self.assertEqual(self.attempts, [1], "the attempt held one slot")
        self.assertEqual(backoff._holders(FORGE, time.time()), [], "freed once the lease is taken")
        self.assertEqual(backoff.remaining(FORGE, backoff.BRANCH), 0)
        self.assertFalse(self.hinted(source))

    def test_busy_slots_or_a_pause_defer_the_lease_without_trying_it(self):
        tickets = [backoff.admit(FORGE)[0] for _ in range(backoff.SLOTS)]
        claims, _source = self.begin(0)
        self.assertEqual((self.outcomes, self.attempts), ([False], []))
        self.assertEqual((claims.lease_deferrals, claims.collisions), (1, 0))
        self.assertIsNone(claims.lease, "no lease object is left to release")
        for ticket in tickets:
            ticket.settle("none")
        backoff.failed(FORGE, time.time(), backoff.BRANCH)
        claims, _source = self.begin(0)
        self.assertEqual((self.outcomes, self.attempts), ([False, False], []))
        self.assertEqual(claims.lease_deferrals, 1)

    def test_a_review_pause_never_defers_a_branch_lease(self):
        backoff.failed(FORGE, time.time(), backoff.REVIEW)
        claims, _source = self.begin(0)
        self.assertEqual((self.outcomes, self.attempts), ([True], [1]))
        self.assertEqual(claims.lease_deferrals, 0)
        self.assertGreater(backoff.remaining(FORGE), 170, "a branch lease leaves the review pause alone")

    def test_a_peer_held_lease_frees_its_slot_and_changes_no_pause(self):
        claims, _source = self.begin(1)
        self.assertEqual(self.outcomes, [False])
        self.assertEqual((claims.collisions, claims.lease_deferrals), (1, 0))
        self.assertEqual(backoff._holders(FORGE, time.time()), [])
        self.assertEqual(backoff.remaining(FORGE, backoff.BRANCH), 0)

    def test_an_unavailable_lease_pauses_the_host_and_hints_its_peers(self):
        from tauceti_worker.config import SourceUnavailable

        _claims, source = self.begin(2)
        self.assertIsInstance(self.outcomes[0], SourceUnavailable)
        self.assertGreater(
            backoff.remaining(FORGE, backoff.BRANCH), 170, "a branch lease timeout pauses the forge's branch leases"
        )
        self.assertEqual(backoff._holders(FORGE, time.time()), [])
        self.assertTrue(self.hinted(source, "fix"), "peers skip the PR before trying its lease")
        self.assertTrue(self.hinted(source, "rebase"), "for every branch-writing stage")
        self.assertIn("branch leases backing off", backoff.blocked(FORGE, backoff.BRANCH))
        self.assertEqual(backoff.blocked(FORGE), "", "reviews on the forge go on")
        self.assertEqual(backoff.remaining(FORGE), 0)

    def test_an_unplaceable_lease_pauses_like_a_timeout_and_says_why(self):
        from tauceti_tools.claims import UnavailableLease

        from tauceti_worker.config import SourceUnavailable

        claims, _source = self.claims()
        repository = types.SimpleNamespace(name="org/repo", clone_url=f"https://{FORGE}/org/repo.git")
        lines = []
        with (
            patch(
                "tauceti_worker.source_claims.lease",
                return_value=UnavailableLease("Forgejo lease repository unavailable: down"),
            ),
            patch("tauceti_tools.forge.RepositoryRef", return_value=repository),
            patch("tauceti_worker.source_claims.log", side_effect=lines.append),
            self.assertRaises(SourceUnavailable),
        ):
            claims.begin_branch_work(self.PR, HEAD, "feature", "org", "repo")
        self.assertEqual(backoff._holders(FORGE, time.time()), [])
        self.assertGreater(
            backoff.remaining(FORGE, backoff.BRANCH), 170, "an unreadable lease repository pauses the branch leases"
        )
        self.assertTrue(any("lease repository unavailable" in line for line in lines), lines)

    def test_a_failing_acquire_frees_its_slot_without_pausing(self):
        self.begin(OSError("boom"))
        self.assertIsInstance(self.outcomes[0], OSError)
        self.assertEqual(backoff._holders(FORGE, time.time()), [])
        self.assertEqual(backoff.remaining(FORGE, backoff.BRANCH), 0, "a local failure says nothing about the forge")

    def test_a_lease_that_cannot_be_built_frees_its_slot(self):
        claims, _source = self.claims()
        repository = types.SimpleNamespace(name="org/repo", clone_url=f"https://{FORGE}/org/repo.git")
        with (
            patch("tauceti_worker.source_claims.lease", side_effect=RuntimeError("jq missing")),
            patch("tauceti_tools.forge.RepositoryRef", return_value=repository),
            self.assertRaises(RuntimeError),
        ):
            claims.begin_branch_work(self.PR, HEAD, "feature", "org", "repo")
        self.assertEqual(backoff._holders(FORGE, time.time()), [])
        self.assertEqual(backoff.remaining(FORGE, backoff.BRANCH), 0)

    def test_a_settlement_that_could_not_be_written_is_retried_when_the_round_ends(self):
        real = backoff.atomic_json
        failures = [OSError("disk"), OSError("disk")]

        def flaky(path, value, **kwargs):
            if path.name.endswith(".slots.json") and "holders" in value and not value["holders"] and failures:
                raise failures.pop()
            return real(path, value, **kwargs)

        with patch.object(backoff, "atomic_json", side_effect=flaky):
            self.begin(0)
        self.assertEqual(self.outcomes, [True])
        self.assertEqual(len(backoff._holders(FORGE, time.time())), 1, "both immediate settlements failed")
        for cleanup in self.cleanups:
            cleanup()
        self.assertEqual(backoff._holders(FORGE, time.time()), [], "the round's cleanup frees the slot")

    def test_a_branch_lease_probes_after_a_pause_and_its_success_ends_it(self):
        path = backoff._path(FORGE, backoff.BRANCH)
        backoff.failed(FORGE, time.time() - 1, backoff.BRANCH)
        end_pause(kind=backoff.BRANCH)
        self.begin(0)
        self.assertEqual(self.outcomes, [True])
        self.assertEqual(backoff.blocked(FORGE, backoff.BRANCH), "")
        self.assertEqual(json.loads(path.read_text())["interval"], 0, "the pause is cleared")
        backoff.failed(FORGE, time.time() - 1, backoff.BRANCH)
        end_pause(kind=backoff.BRANCH)
        interval = json.loads(path.read_text())["interval"]
        self.begin(2)
        self.assertEqual(json.loads(path.read_text())["interval"], interval * 2, "a failed probe doubles it")
        self.assertFalse(backoff._path(FORGE).exists(), "branch probes never write the review record")


class Kinds(Base):
    """Decision 378: reviews and branch leases share the slots but have separate pauses and probes."""

    def test_each_kind_pauses_and_probes_alone_and_shares_the_slots(self):
        now = 10_000.0
        backoff.failed(FORGE, now - 30, backoff.REVIEW, now=now)
        self.assertGreater(backoff.remaining(FORGE, now=now), 0)
        self.assertEqual(backoff.remaining(FORGE, backoff.BRANCH, now=now), 0)
        branch = backoff.admit(FORGE, backoff.BRANCH, now=now + 1)[0]
        self.assertTrue(branch and not branch.probe, "a review pause admits branch leases")
        branch.settle("failed", now=now + 2)
        until = max(
            json.loads(backoff._path(FORGE, kind).read_text())["until"] for kind in (backoff.REVIEW, backoff.BRANCH)
        )
        # Both pauses have run out: each kind has its own probe, and one does not hold the other.
        review_probe = backoff.admit(FORGE, backoff.REVIEW, now=until + 1)[0]
        branch_probe = backoff.admit(FORGE, backoff.BRANCH, now=until + 1)[0]
        self.assertTrue(review_probe.probe and branch_probe.probe)
        self.assertIn("review leases backing off host-wide; a peer is probing", backoff.blocked(FORGE, now=until + 2))
        self.assertIn("branch leases", backoff.blocked(FORGE, backoff.BRANCH, now=until + 2))
        review_probe.settle("leased", now=until + 3)
        self.assertEqual(backoff.blocked(FORGE, now=until + 4), "")
        self.assertIn("probing", backoff.blocked(FORGE, backoff.BRANCH, now=until + 4), "the branch probe stays")
        self.assertGreater(json.loads(backoff._path(FORGE, backoff.BRANCH).read_text())["interval"], 0)
        branch_probe.settle("leased", now=until + 5)
        self.assertEqual(backoff.blocked(FORGE, backoff.BRANCH, now=until + 6), "")
        # The slot limit counts both kinds together.
        tickets = [backoff.admit(FORGE, kind, now=until + 7)[0] for kind in ("review", "branch") * 2]
        self.assertTrue(all(tickets))
        for kind in (backoff.REVIEW, backoff.BRANCH):
            self.assertIn("in flight", backoff.admit(FORGE, kind, now=until + 8)[1])

    def test_a_record_and_slots_written_before_the_split_still_hold_reviews(self):
        now = time.time()
        path = backoff._path(FORGE)
        path.parent.mkdir(parents=True)
        self.assertEqual(path.name, f"{FORGE}.json", "the review record keeps its name")
        path.write_text(json.dumps({"since": now - 300, "until": now - 1, "interval": 240}))
        old_probe = {"token": "old", "pid": os.getpid(), "at": now - 5}
        backoff._slots_path(FORGE).write_text(json.dumps({"holders": [old_probe], "probe": old_probe}))
        self.assertIn("review leases backing off host-wide; a peer is probing", backoff.blocked(FORGE, now=now))
        self.assertEqual(backoff.blocked(FORGE, backoff.BRANCH, now=now), "")
        ticket = backoff.admit(FORGE, backoff.BRANCH, now=now)[0]
        self.assertTrue(ticket and not ticket.probe)
        ticket.settle("none", now=now + 1)
        slots = json.loads(backoff._slots_path(FORGE).read_text())
        self.assertEqual(slots, {"holders": [old_probe], "probe": old_probe}, "the review probe is kept")

    def test_a_probe_needs_a_free_slot_like_any_attempt(self):
        now = 10_000.0
        for kind, other in ((backoff.REVIEW, backoff.BRANCH), (backoff.BRANCH, backoff.REVIEW)):
            with self.subTest(probe=kind):
                backoff.failed(FORGE, now - 30, kind, now=now)
                until = json.loads(backoff._path(FORGE, kind).read_text())["until"]
                tickets = [backoff.admit(FORGE, other, now=until + 1)[0] for _ in range(backoff.SLOTS)]
                self.assertTrue(all(tickets), f"{other} leases fill every slot")
                ticket, why = backoff.admit(FORGE, kind, now=until + 2)
                self.assertIsNone(ticket, "no fifth attempt, even to probe")
                self.assertIn("in flight", why)
                self.assertIn("in flight", backoff.blocked(FORGE, kind, now=until + 2))
                tickets[0].settle("leased", now=until + 3)
                probe = backoff.admit(FORGE, kind, now=until + 4)[0]
                self.assertTrue(probe and probe.probe, "the probe goes once a slot is free")
                probe.settle("leased", now=until + 5)
                for ticket in tickets[1:]:
                    ticket.settle("none", now=until + 6)
                now = until + 10

    def test_an_old_workers_review_probe_can_take_a_fifth_slot_during_a_live_update(self):
        # Documented in docs/workers.md: an old worker admits a probe before counting the slots, so
        # while old and new workers run side by side, an old review probe can join four branch leases.
        now = 10_000.0
        backoff.failed(FORGE, now - 30, backoff.REVIEW, now=now)
        until = json.loads(backoff._path(FORGE).read_text())["until"]
        tickets = [backoff.admit(FORGE, backoff.BRANCH, now=until + 1)[0] for _ in range(backoff.SLOTS)]
        self.assertTrue(all(tickets))
        self.assertIsNone(backoff.admit(FORGE, backoff.REVIEW, now=until + 2)[0], "a new worker waits")
        self.legacy_admit(until + 2, review_pending=True)
        self.assertEqual(len(backoff._holders(FORGE, until + 3)), backoff.SLOTS + 1)
        self.assertIn("probing", backoff.blocked(FORGE, now=until + 3), "new workers see the old probe")

    def test_a_dropped_outcome_never_touches_a_newer_pause(self):
        real = backoff.atomic_json
        broken = [True]

        def flaky(path, value, **kwargs):
            if path == backoff._path(FORGE, backoff.BRANCH) and broken[0]:
                raise OSError("read-only")
            return real(path, value, **kwargs)

        now = 10_000.0
        backoff.failed(FORGE, now - 600, backoff.BRANCH, now=now - 500)  # an older, cleared pause
        backoff.succeeded(FORGE, now - 400, backoff.BRANCH, now=now - 400)
        ticket = backoff.admit(FORGE, backoff.BRANCH, now=now)[0]
        with patch.object(backoff, "atomic_json", side_effect=flaky):
            ticket.settle("failed", now=now + 1)
        broken[0] = False
        self.assertTrue(ticket.settled, "the slot is free, so nothing is left to retry")
        # A peer's capped pause, dated after the dropped outcome, survives a later settle call.
        capped = {"since": now + 100, "until": now + 100 + backoff.CAP_S, "interval": backoff.CAP_S}
        backoff._path(FORGE, backoff.BRANCH).write_text(json.dumps(capped))
        ticket.settle("failed", now=now + 120)
        self.assertEqual(json.loads(backoff._path(FORGE, backoff.BRANCH).read_text()), capped)

    def test_a_retry_frees_the_slot_but_never_replays_the_outcome(self):
        real = backoff.atomic_json
        failures = {"slots": 1}

        def flaky(path, value, **kwargs):
            if path == backoff._slots_path(FORGE) and not value["holders"] and failures["slots"]:
                failures["slots"] -= 1
                raise OSError("disk full")
            return real(path, value, **kwargs)

        now = 10_000.0
        # A newer pause, capped and dated well after the retried outcome, must survive the retry.
        ticket = backoff.admit(FORGE, backoff.BRANCH, now=now)[0]
        with patch.object(backoff, "atomic_json", side_effect=flaky):
            ticket.settle("leased", now=now + 1)
        self.assertFalse(ticket.settled, "the slot write failed")
        backoff.failed(FORGE, now + 500, backoff.BRANCH, now=now + 500)
        record = json.loads(backoff._path(FORGE, backoff.BRANCH).read_text())
        ticket.settle("leased", now=now + 600)
        self.assertTrue(ticket.settled)
        self.assertEqual(backoff._holders(FORGE, now + 601), [])
        self.assertEqual(json.loads(backoff._path(FORGE, backoff.BRANCH).read_text()), record, "untouched")
        # Likewise when even the lock could not be taken: the outcome is dropped, not dated later.
        backoff._path(FORGE, backoff.BRANCH).unlink()
        ticket = backoff.admit(FORGE, backoff.BRANCH, now=now + 700)[0]
        real_locked = backoff._locked
        with patch.object(backoff, "_locked", side_effect=OSError("no lock")):
            ticket.settle("failed", now=now + 701)
        self.assertFalse(ticket.settled)
        with patch.object(backoff, "_locked", side_effect=real_locked):
            ticket.settle("failed", now=now + 900)
        self.assertTrue(ticket.settled)
        self.assertFalse(backoff._path(FORGE, backoff.BRANCH).exists(), "no late pause from a retry")

    def legacy_admit(self, now, review_pending=False):
        """The slots write of admit() before the kinds split (371ea84aa): it keeps the live holders
        as they are and only the top-level `probe`."""
        holders, probe = backoff._slots(FORGE, now)
        entry = {"token": f"legacy-{len(holders)}", "pid": os.getpid(), "at": now}
        value = {"holders": [*holders, entry]}
        if review_pending:
            value["probe"] = entry
        elif probe:
            value["probe"] = probe  # an old admission sees a live probe only as a refusal; kept here
        backoff._slots_path(FORGE).write_text(json.dumps(value))
        return entry

    def legacy_settle(self, token, now):
        """The slots write of Ticket.settle() before the kinds split (371ea84aa)."""
        holders, probe = backoff._slots(FORGE, now)
        value = {"holders": [entry for entry in holders if entry["token"] != token]}
        if probe and probe["token"] != token:
            value["probe"] = probe
        backoff._slots_path(FORGE).write_text(json.dumps(value))

    def test_writers_from_before_the_split_keep_the_branch_probe(self):
        now = time.time()
        backoff.failed(FORGE, now - 600, backoff.BRANCH, now=now - 500)
        path = backoff._path(FORGE, backoff.BRANCH)
        record = json.loads(path.read_text())
        record.update(until=now - 1)
        path.write_text(json.dumps(record))
        probe = backoff.admit(FORGE, backoff.BRANCH, now=now)[0]
        self.assertTrue(probe and probe.probe)
        # An old worker admits a lease attempt, then settles it: both rewrite the slots file.
        entry = self.legacy_admit(now + 1)
        self.assertIn("probing", backoff.blocked(FORGE, backoff.BRANCH, now=now + 2), "kept by an old admission")
        self.assertIsNone(backoff.admit(FORGE, backoff.BRANCH, now=now + 2)[0], "no second branch probe")
        self.legacy_settle(entry["token"], now + 3)
        self.assertIn("probing", backoff.blocked(FORGE, backoff.BRANCH, now=now + 4), "kept by an old settlement")
        self.assertIsNone(backoff.admit(FORGE, backoff.BRANCH, now=now + 4)[0], "no second branch probe")
        probe.settle("leased", now=now + 5)
        self.assertEqual(backoff.blocked(FORGE, backoff.BRANCH, now=now + 6), "")

    def test_a_pause_that_cannot_be_written_still_frees_the_slot(self):
        real = backoff.atomic_json
        broken = [True]

        def flaky(path, value, **kwargs):
            if path == backoff._path(FORGE, backoff.BRANCH) and broken[0]:
                raise OSError("read-only")
            return real(path, value, **kwargs)

        tickets = [backoff.admit(FORGE, backoff.BRANCH)[0] for _ in range(backoff.SLOTS)]
        with patch.object(backoff, "atomic_json", side_effect=flaky):
            for ticket in tickets:
                ticket.settle("failed")
                self.assertTrue(ticket.settled, "settled once the slot is free")
        self.assertEqual(backoff._holders(FORGE, time.time()), [], "every finished attempt freed its slot")
        self.assertTrue(backoff.admit(FORGE, backoff.REVIEW)[0], "reviews find a free slot")
        self.assertEqual(backoff.remaining(FORGE, backoff.BRANCH), 0, "the unwritable pause reads as none")

    def test_branch_records_cannot_collide_with_another_forges(self):
        self.assertEqual(backoff._path(FORGE, backoff.BRANCH).parent.name, "branch")
        self.assertNotEqual(backoff._path(FORGE, backoff.BRANCH), backoff._path(FORGE + ".branch"))
        self.assertEqual(backoff._path(FORGE).parent, backoff._slots_path(FORGE).parent)
        backoff.failed(FORGE + ".branch", time.time())
        self.assertEqual(backoff.remaining(FORGE, backoff.BRANCH), 0)


class ReviewCapClosure(Base):
    """A closure at the review-error cap keeps its retry time when branch leases turn it away."""

    def setUp(self):
        super().setUp()
        self.w = types.SimpleNamespace(
            counters=Counters(),
            claims=types.SimpleNamespace(lease_deferrals=0),
            cfg=types.SimpleNamespace(state=self.root, logdir=self.root, wid="w1"),
        )
        self.c = types.SimpleNamespace(pr=10, head=HEAD)
        self.key = wu.review_cap_close_key(10)

    def close(self, outcome):
        def closing(w, *_args, **_kwargs):
            if outcome == "deferred":
                w.claims.lease_deferrals += 1
                return None
            if outcome == "timeout":
                from tauceti_worker.config import BranchLeaseUnavailable

                raise BranchLeaseUnavailable("Forgejo branch claim unavailable before starting repair")
            return None  # declined by the PR itself: a `keep` label, a moved head, a peer's claim

        with (
            patch.object(wu, "_close_owned_pr", side_effect=closing),
            patch.object(wu, "read_review_failure", return_value=None),
            patch.object(wu, "recover_review_failures", return_value=None),
            patch.object(wu, "public_review_failure", return_value=""),
        ):
            return wu._close_review_capped_pr(self.w, None, self.c)

    def test_a_deferral_or_lease_timeout_keeps_the_retry_time_and_a_decline_spends_it(self):
        from tauceti_worker.config import BranchLeaseUnavailable

        self.w.counters.write(self.key, 123)
        self.assertIsNone(self.close("deferred"))
        self.assertEqual(self.w.counters.read(self.key), 123, "a deferral never reached the PR")
        with self.assertRaises(BranchLeaseUnavailable):
            self.close("timeout")
        self.assertEqual(self.w.counters.read(self.key), 123, "nor did a lease that timed out")
        self.assertIsNone(self.close("declined"))
        self.assertGreater(self.w.counters.read(self.key), time.time() + 5 * 3600, "a declined close waits")


if __name__ == "__main__":
    unittest.main()
