"""A credit refusal pauses the host's Claude API reviews, and a served probe resumes them.

In the November 2026 outage the Anthropic API answered every call with HTTP 400 "Credit balance is
too low". The review engine filed each refused rubric as `unknown_error`, ran the next one, and
either withheld the round or posted a scoreboard with `error` rows; the worker charged the PR and
backed off only that worker, so a 60-worker host kept starting about 27 reviews per 30 minutes.

Pinned here:

  1. The API shim recognises Claude Code's credit refusal from its error metadata, never from model
     text, and tells the round's API context. In a review, the shim then reports a local admission
     refusal, which the engine counts toward its provider-down abort, and refuses the review's
     later calls locally. Other stages keep their own handling.
  2. The host-wide pause: 5 minutes, doubling per refused probe to a 1-hour cap; one probe at a
     time; reviews already in flight do not escalate it; a probe that never reached the provider
     hands the probe back.
  3. do_review: a credit refusal is not charged, records no failure and starts the pause; a review
     the provider served clears it.
  4. A round skips paused reviews and still does other work.
  5. Recovery end to end: refusals, probes, the refill, and every worker reviewing again with no
     manual step.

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
from fixtures.usage_supervisor_retire import retire_usage_supervisor

install_runtime_stub()

from tauceti_worker import claude_api, provider_pause  # noqa: E402
from tauceti_worker import work_units as wu  # noqa: E402
from tauceti_worker.claude_api import ClaudeAPIContext  # noqa: E402
from tauceti_worker.claude_api_client import credit_refusal  # noqa: E402
from tauceti_worker.config import ClaimCollision, NoProgress  # noqa: E402
from tauceti_worker.constants import REVIEW_PROVIDER_DOWN_EXIT  # noqa: E402
from tauceti_worker.review_diagnostics import classify_failure, read_review_failure  # noqa: E402

FIXTURE = REPO / "tests/fixtures/claude_credit_refusal_2_1_316.jsonl"
HEAD = "a" * 40

NATIVE = """#!/usr/bin/env python3
import json, os, sys
if sys.argv[1:3] == ['auth', 'status']:
    print(json.dumps({'authMethod': 'api_key'}))
    sys.exit(0)
if os.environ.get('FAKE_CREDIT_REFUSAL'):
    with open(os.environ['FAKE_CREDIT_REFUSAL']) as events:
        for line in events:
            print(line.strip(), flush=True)
    sys.exit(1)
print(json.dumps({'type': 'result', 'subtype': 'success', 'session_id': str(os.getpid()),
                  'total_cost_usd': 1, 'result': 'done'}), flush=True)
"""


class Counters:
    def __init__(self):
        self.v = {}

    def read(self, k):
        return self.v.get(k, 0)

    def incr(self, k):
        self.v[k] = self.v.get(k, 0) + 1
        return self.v[k]

    def write(self, k, n):
        self.v[k] = n


def fake_worker(state, wid="w1"):
    return types.SimpleNamespace(
        cfg=types.SimpleNamespace(state=state, logdir=state, wid=wid, store_dir=state / "store"),
        counters=Counters(),
        rs=types.SimpleNamespace(bust=lambda pr: None, review_rounds=lambda pr, c: 0),
        gh=types.SimpleNamespace(
            repo="TauCetiProject/TauCeti", add_reaction=lambda i: True, remove_reaction=lambda i: True
        ),
    )


class Context:
    """Stands in for the round's ClaudeAPIContext in do_review."""

    def __init__(self, *, refused=False, launched=True, served_at=None):
        self.credit_refused = refused
        self.launched = launched
        # A served call is admitted now unless the test says when.
        self.served = [time.time() if served_at is None else served_at] if launched and not refused else []
        self.blocked_reason = None

    def failed(self):
        self.served = []
        return self


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        # Runs before the cleanup above: a real ClaudeAPIContext starts a detached usage supervisor
        # that writes into budget/ until retired, which races the directory's deletion.
        self.addCleanup(self.retire_supervisor)
        env = patch.dict(
            os.environ,
            {"TAUCETI_BUDGET_DIR": str(self.root / "budget"), "TAUCETI_CLAUDE_BILLING": "api"},
        )
        env.start()
        self.addCleanup(env.stop)

    def retire_supervisor(self):
        self.assertTrue(retire_usage_supervisor(self.root / "budget"), "test usage supervisor did not retire")

    def review(self, w, rc, context, pr=42):
        """do_review with the engine stubbed to exit `rc` inside the given API context."""
        c = types.SimpleNamespace(pr=pr, head=HEAD, contest=None, contest_reply_id=None)
        (w.cfg.state / "store").mkdir(parents=True, exist_ok=True)
        with (
            patch.object(wu, "run_to_logfile", return_value=rc),
            patch.object(wu, "_sync_review_outbox", return_value=0),
            patch.object(wu, "me", return_value="tester"),
            patch.object(claude_api, "CURRENT_CONTEXT", context),
        ):
            return wu.do_review(w, types.SimpleNamespace(), c, types.SimpleNamespace(work_model="claude"), False)


class ShimDetection(Base):
    def test_only_cli_error_metadata_is_a_credit_refusal(self):
        events = [json.loads(line) for line in FIXTURE.read_text().splitlines()]
        self.assertTrue(credit_refusal(events[0]), "the captured Claude 2.1.316 refusal")
        self.assertFalse(credit_refusal(events[1]), "the result event is not counted twice")
        text = {"type": "assistant", "message": {"content": [{"type": "text", "text": "Credit balance is too low"}]}}
        self.assertFalse(credit_refusal(text), "model text alone is never a refusal")
        status_only = {**text, "is_api_error_message": True, "api_error_status": 400}
        self.assertTrue(credit_refusal(status_only), "an API error message with the 400 and the wording")
        other = {**status_only, "message": {"content": [{"type": "text", "text": "prompt is too long"}]}}
        self.assertFalse(credit_refusal(other), "another 400 is not a credit refusal")

    def test_a_refused_review_stops_and_refuses_its_later_calls_locally(self):
        native = self.root / "native-claude"
        native.write_text(NATIVE)
        native.chmod(0o700)
        env = patch.dict(
            os.environ,
            {
                "TAUCETI_CLAUDE_CMD": str(native),
                "ANTHROPIC_API_KEY": "fake-api-key",
                "TAUCETI_USE_BUDGET": "",
                "FAKE_CREDIT_REFUSAL": str(FIXTURE),
            },
        )
        env.start()
        self.addCleanup(env.stop)

        def claude():
            return subprocess.run(
                ["claude", "-p", "hello", "--model", "opus", "--output-format", "stream-json"],
                capture_output=True,
                text=True,
            )

        marker = "tauceti-local-admission: provider credit balance exhausted"
        for phase in ("review", "rebase"):
            with self.subTest(phase=phase):
                context = ClaudeAPIContext("worker1", phase)
                context.enabled = False
                with context:
                    first = claude()
                    self.assertEqual(first.returncode, 1)
                    self.assertTrue(context.credit_refused)
                    self.assertTrue(claude_api.credit_refused())
                    self.assertFalse(claude_api.provider_served())
                    # The engine reads the shim's stderr: a provider-down kind only for a review.
                    self.assertEqual(marker in first.stderr, phase == "review", first.stderr)
                    second = claude()
                    if phase == "review":
                        self.assertEqual(second.returncode, 75)
                        self.assertIn(marker, second.stderr)
                        self.assertEqual(len(context.invocations), 1, "the second call never launched")
                    else:
                        self.assertEqual(second.returncode, 1, "other stages keep their own handling")
                    self.assertIsNone(context.blocked_reason, "not an admission wait for the loop")
        os.environ.pop("FAKE_CREDIT_REFUSAL")
        context = ClaudeAPIContext("worker1", "review")
        context.enabled = False
        with context:
            self.assertEqual(claude().returncode, 0)
            self.assertTrue(claude_api.provider_served())
            self.assertFalse(claude_api.credit_refused())

    def test_the_review_marker_does_not_depend_on_the_bridge_answer(self):
        from tauceti_worker import claude_api_client as client

        events = FIXTURE.read_text()
        root = self.root / "shim"
        (root / "bridge" / "inbox").mkdir(parents=True)
        (root / "config.json").write_text(
            json.dumps(
                {
                    "key": "fake",
                    "bridge": str(root / "bridge"),
                    "command": ["fake-claude"],
                    "usage_dir": str(root / "usage"),
                    "phase": "review",
                }
            )
        )

        settled = []

        def request(directory, action, **fields):
            if action == "admit":
                return {"allowed": True, "id": fields["id"]}
            if action == "provider-refusal":
                raise RuntimeError("API accounting bridge unavailable")
            if action == "settle":
                settled.append(fields)
            return {"ok": True}

        import contextlib
        import io

        native = types.SimpleNamespace(stdout=io.StringIO(events), wait=lambda: 1)
        err = io.StringIO()
        with (
            patch.object(client, "__file__", str(root / "shim.py")),
            patch.object(sys, "argv", ["claude", "-p", "hi", "--output-format", "stream-json"]),
            patch.object(client, "api_environment", return_value={}),
            patch.object(client, "authenticate"),
            patch.object(client, "request", request),
            patch.object(client.subprocess, "Popen", return_value=native),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(err),
        ):
            self.assertEqual(client.main(), 1)
        self.assertIn("tauceti-local-admission: provider credit balance exhausted", err.getvalue())
        # The receipt records the refusal, so the supervisor can release its reservation.
        self.assertEqual([(r["refusal"], r["provisional"]) for r in settled], [("credit", True)])
        receipt = json.loads((root / "bridge" / "inbox" / (settled[0]["id"] + ".receipt")).read_text())
        self.assertEqual(receipt["refusal"], "credit")

    def test_credit_text_is_published_as_provider_unavailable(self):
        for line in (
            "Credit balance is too low",
            "review aborted: the provider's API credit balance is exhausted (every configured provider failed)",
        ):
            self.assertEqual(classify_failure(line), "provider-unavailable", line)


class HostPause(Base):
    def test_interval_doubles_per_refused_probe_to_the_cap(self):
        now = 1000.0
        record = provider_pause.refused("w1", now=now)
        self.assertEqual(record["interval"], 300)
        self.assertEqual(record["until"], now + 300)
        # Reviews already in flight when the outage began do not escalate it.
        record = provider_pause.refused("w2", now=now + 5)
        self.assertEqual((record["interval"], record["until"]), (300, now + 300))
        self.assertEqual(provider_pause.admit("w3", now=now + 10)[0], False)
        intervals = []
        for _ in range(6):
            now = provider_pause.state()["until"] + 1
            self.assertEqual(provider_pause.admit("w1", now=now), (True, "probe"))
            allowed, why = provider_pause.admit("w2", now=now + 1)
            self.assertFalse(allowed, "one probe at a time")
            self.assertIn("probing", why)
            intervals.append(provider_pause.refused("w1", now=now + 2)["interval"])
        self.assertEqual(intervals, [600, 1200, 2400, 3600, 3600, 3600])

    def test_a_probe_that_never_reached_the_provider_is_handed_on(self):
        provider_pause.refused("w1", now=1000)
        self.assertEqual(provider_pause.admit("w1", now=1400), (True, "probe"))
        self.assertTrue(provider_pause.admit("w1", now=1401)[0], "the holder may try its next candidate")
        provider_pause.release("w1")
        self.assertEqual(provider_pause.admit("w2", now=1402), (True, "probe"))
        # A holder that vanished holds the probe for at most the lease.
        later = 1402 + provider_pause.PROBE_LEASE_S + 1
        self.assertEqual(provider_pause.admit("w3", now=later), (True, "probe"))

    def test_blocked_agrees_with_admit_and_changes_nothing(self):
        self.assertEqual(provider_pause.blocked("w1", now=900), "")
        provider_pause.refused("w1", now=1000)
        before = provider_pause.state()
        self.assertIn("next probe in", provider_pause.blocked("w2", now=1100))
        self.assertEqual(provider_pause.blocked("w2", now=1400), "", "a due probe is left to admit")
        self.assertEqual(provider_pause.state(), before, "blocked never takes the probe")
        self.assertEqual(provider_pause.admit("w2", now=1400), (True, "probe"))
        self.assertEqual(provider_pause.blocked("w2", now=1401), "", "the probe holder may try its candidates")
        self.assertIn("is probing", provider_pause.blocked("w3", now=1401))
        self.assertEqual(provider_pause.admit("w3", now=1401)[1], provider_pause.blocked("w3", now=1401))

    def test_a_late_refusal_keeps_another_workers_live_probe(self):
        provider_pause.refused("w1", now=1000)
        self.assertEqual(provider_pause.admit("w2", now=1400), (True, "probe"))
        record = provider_pause.refused("w3", now=1401)  # a review that began before the pause ended
        self.assertEqual((record["interval"], record["probe_holder"]), (300, "w2"))
        self.assertEqual(provider_pause.refused("w2", now=1402)["interval"], 600, "the probe's own refusal")

    def test_only_a_call_admitted_after_the_latest_refusal_lifts_the_pause(self):
        provider_pause.refused("w1", now=1000)
        self.assertIsNone(provider_pause.served("w2", 999), "a call already running at the refusal")
        self.assertIsNotNone(provider_pause.state())
        self.assertIsNotNone(provider_pause.served("w2", 1001))
        self.assertIsNone(provider_pause.state())

    def test_only_claude_api_reviews_pause(self):
        self.assertTrue(provider_pause.applies("claude"))
        self.assertFalse(provider_pause.applies("claude,codex"), "another provider can still review")
        self.assertFalse(provider_pause.applies("codex"))
        self.assertFalse(provider_pause.applies(""))
        with patch.dict(os.environ, {"TAUCETI_CLAUDE_BILLING": "subscription"}):
            self.assertFalse(provider_pause.applies("claude"), "subscription limits have their own waits")

    def test_an_unreadable_record_never_stops_work(self):
        path = self.root / "budget/provider-pause/claude-api.json"
        path.parent.mkdir(parents=True)
        path.write_text("{not json")
        self.assertEqual(provider_pause.admit("w1"), (True, ""))


class ReviewOutcomes(Base):
    def test_a_credit_refusal_is_not_charged_and_starts_the_pause(self):
        w = fake_worker(self.root)
        for rc in (REVIEW_PROVIDER_DOWN_EXIT, 1, 4):
            with self.subTest(rc=rc), self.assertRaises(NoProgress) as caught:
                self.review(w, rc, Context(refused=True))
            self.assertIn("credit balance exhausted", str(caught.exception))
            self.assertIn("not charged", str(caught.exception))
        self.assertEqual(w.counters.read("review-err-42"), 0)
        self.assertFalse(read_review_failure(self.root, 42), "no failure to publish")
        record = provider_pause.state()
        self.assertIsNotNone(record)
        self.assertEqual(record["interval"], 300)

    def test_a_served_review_clears_the_pause_and_an_unlaunched_one_hands_back_the_probe(self):
        w = fake_worker(self.root)
        provider_pause.refused("w9", now=time.time() - 400)
        self.assertEqual(provider_pause.admit("w1"), (True, "probe"))
        # The head moved before inference: no call was made, so no evidence either way.
        with patch.object(wu, "REVIEW_HEAD_CHANGED_EXIT", 7), patch("tauceti_worker.state_repair.repair_selected"):
            self.assertIsNone(self.review(w, 7, Context(launched=False)))
        self.assertIsNotNone(provider_pause.state())
        self.assertNotIn("probe_holder", provider_pause.state())
        self.assertEqual(provider_pause.admit("w1"), (True, "probe"))
        # A call that failed some other way (transport, another HTTP error) is no evidence of recovery.
        with self.assertRaises(NoProgress):
            self.review(w, REVIEW_PROVIDER_DOWN_EXIT, Context(launched=True, served_at=None, refused=False).failed())
        self.assertIsNotNone(provider_pause.state())
        self.assertEqual(provider_pause.admit("w1"), (True, "probe"))
        self.assertEqual(self.review(w, 0, Context()), 0)
        self.assertIsNone(provider_pause.state(), "the refill needs no manual step")


class RoundSelection(Base):
    def round(self, candidates):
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
            patch.dict(os.environ, {"TAUCETI_REVIEW_FIRST": "1", "TAUCETI_ROADMAP_SKIP": ""}),
        ):
            try:
                result = run_round(w, opts, prepared_survey=prepared)
            except NoProgress as error:
                result = error
        return result, calls

    def test_paused_reviews_are_skipped_and_other_work_still_runs(self):
        provider_pause.refused("w9")
        result, calls = self.round([("review", 10), ("rebase", 20)])
        self.assertEqual((result, calls), (0, [("rebase", 20)]))
        result, calls = self.round([("review", 10)])
        # Unavailable like a peer-claimed review, so the loop keeps its short collision naps.
        self.assertIsInstance(result, ClaimCollision)
        self.assertEqual(calls, [], "no review starts while paused")
        self.assertEqual(self.claim_reads, [], "a paused review costs no claim read (a GitHub Git request)")
        provider_pause.served("w9", time.time() + 1)
        result, calls = self.round([("review", 10), ("rebase", 20)])
        self.assertEqual((result, calls), (0, [("review", 10)]))


class Recovery(Base):
    def test_outage_probes_refill_and_every_worker_resumes(self):
        workers = [fake_worker(self.root / f"w{n}", wid=f"w{n}") for n in range(3)]
        clock = [10_000.0]

        def admit(w):
            return provider_pause.admit(w.cfg.wid, now=clock[0])[0]

        # The outage: the first refused review pauses the host.
        with patch("tauceti_worker.provider_pause.time.time", lambda: clock[0]):
            with self.assertRaises(NoProgress):
                self.review(workers[0], REVIEW_PROVIDER_DOWN_EXIT, Context(refused=True))
        self.assertEqual([admit(w) for w in workers], [False, False, False])
        # Two refused probes: 300 s, then 600 s, then 1200 s.
        for expected in (600, 1200):
            clock[0] = provider_pause.state()["until"] + 1
            self.assertEqual([admit(w) for w in workers], [True, False, False])
            with patch("tauceti_worker.provider_pause.time.time", lambda: clock[0]):
                with self.assertRaises(NoProgress):
                    self.review(workers[0], REVIEW_PROVIDER_DOWN_EXIT, Context(refused=True))
            self.assertEqual(provider_pause.state()["interval"], expected)
        # The account is refilled; the next probe is served, and every worker reviews again.
        clock[0] = provider_pause.state()["until"] + 1
        self.assertEqual([admit(w) for w in workers], [True, False, False])
        self.assertEqual(self.review(workers[0], 0, Context(served_at=clock[0] + 1)), 0)
        self.assertIsNone(provider_pause.state())
        self.assertEqual([admit(w) for w in workers], [True, True, True])
        self.assertTrue(all(w.counters.read("review-err-42") == 0 for w in workers))


if __name__ == "__main__":
    unittest.main()
