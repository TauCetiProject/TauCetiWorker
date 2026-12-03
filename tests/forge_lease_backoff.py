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

Exit 0 = all assertions hold; 1 = a mismatch.
"""

from __future__ import annotations

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import json
import os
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

    def review(self, w, rc, output=""):
        c = types.SimpleNamespace(pr=42, head=HEAD, contest=None, contest_reply_id=None)

        def engine(_argv, logf, *_args, **_kwargs):
            Path(logf).write_text("PR #42 head: aaaaaaaaaaaa\n" + output)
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
            time.sleep(0.01)
            self.assertEqual(self.review(w, 0), 0)
            self.assertEqual(backoff.remaining(FORGE), 0)

    def test_github_reviews_never_start_the_pause(self):
        w = self.worker()
        with self.native(None):
            with self.assertRaises(ReviewSourceUnavailable):
                self.review(w, wu.REVIEW_PREPARATION_WAIT_EXIT, CLAIM_LINE)
        self.assertFalse((self.root / "budget" / "forge-lease-backoff").exists())


class RoundSelection(Base):
    def round(self, candidates, source=SOURCE):
        from tauceti_worker.survey import Candidate, Survey
        from tauceti_worker.work_units import RoundOpts, run_round

        prepared = Survey(worker_id="w1", roadmap_only="auto")
        prepared._round_scope = (True, False)
        for stage, pr in candidates:
            prepared.kind(stage).actionable = [Candidate(pr, HEAD)]
        cfg = types.SimpleNamespace(wid="w1", sbcache=self.root / "sb", store_dir=self.root / "review", state=self.root)
        w = types.SimpleNamespace(
            cfg=cfg,
            gh=types.SimpleNamespace(repo="org/repo"),
            claims=types.SimpleNamespace(),
            rs=None,
            counters=Counters(),
        )
        opts = RoundOpts(
            only=["rebase", "review"], agent="claude", work_model="claude", sandbox_host=True, dry_run=False
        )
        calls = []
        claim_reads = self.claim_reads = []

        def perform(stage, _w, _sv, candidate, _opts):
            calls.append((stage, candidate.pr))
            return 0

        with (
            self.native(source),
            patch.object(wu, "dispatch", side_effect=perform),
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
                os.environ, {"TAUCETI_REVIEW_FIRST": "1", "TAUCETI_ROADMAP_SKIP": "", "TAUCETI_NEW_PR_FORGE": "none"}
            ),
        ):
            try:
                result = run_round(w, opts, prepared_survey=prepared)
            except NoProgress as error:
                result = error
        return result, calls

    def test_paused_forge_reviews_are_skipped_and_other_work_still_runs(self):
        backoff.failed(FORGE, time.time())
        result, calls = self.round([("review", 10), ("rebase", 20)])
        self.assertEqual((result, calls), (0, [("rebase", 20)]))
        result, calls = self.round([("review", 10)])
        self.assertIsInstance(result, ClaimCollision, "the loop keeps its short collision naps")
        self.assertEqual(calls, [])
        self.assertEqual(self.claim_reads, [], "a paused review costs no claim read on the forge")
        # GitHub reviews are unaffected.
        result, calls = self.round([("review", 10), ("rebase", 20)], source=None)
        self.assertEqual((result, calls), (0, [("review", 10)]))
        # Once the pause has expired, the forge's reviews run again.
        backoff._path(FORGE).unlink()
        result, calls = self.round([("review", 10), ("rebase", 20)])
        self.assertEqual((result, calls), (0, [("review", 10)]))


if __name__ == "__main__":
    unittest.main()
