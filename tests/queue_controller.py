#!/usr/bin/env python3
"""The queue controller's unit behaviours: settings, approval intake, events, the draw, tasks, holds, comments, status.

The end-to-end flows are in tests/queue_fixture.py; this file checks the controller's individual
decisions against the fake GitHub without driving whole head cycles.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import dataclasses
import json
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from tauceti_queue import chain, diagnostics, feeds  # noqa: E402
from tauceti_queue.controller import (  # noqa: E402
    CONTROL_EVIDENCE,
    DEFAULT_SETTINGS,
    LIVE_PROGRESS_SECONDS,
    LOG_GRACE_SECONDS,
    LOST_IN_PROGRESS,
    MERGED_TITLE_PREFIX,
    STATUS_SCHEMA,
    VERDICT_CONTEXTS,
    ControllerError,
    ControllerLock,
    TaskError,
    live_progress_at,
)
from tauceti_queue.fakes import Resolution, ScriptedAgent, make_controller, reopen_controller, run_git  # noqa: E402
from tauceti_queue.ports import AGENT_INSTRUCTION  # noqa: E402
from tauceti_queue.store import loads  # noqa: E402

PROJECT = "TauCetiProject/TauCeti"


class ControllerCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.controller, self.github, self.repo, self.clock = make_controller(self.root)
        self.addCleanup(self.controller.store.close)
        self.github.admins.add("admin-worker")

    def approve(self, number, files, **kwargs):
        head = self.github.create_pr(number, files, **kwargs)
        return head, self.controller.approve(PROJECT, number, head, "reviewer")

    def failing_head(self):
        self.github.ci_policy = lambda *_: ("fail", [{"kind": "compiler", "module": "M.lean", "message": "boom"}])
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        self.github.complete_runs()
        self.controller.handle_event("status", {"sha": self.github.runs[0].head_sha, "context": "build"})
        self.controller.tick()
        return self.controller.store.row("batches", {"state": "head"})


class RepairCheckOwnership(ControllerCase):
    def test_claims_name_no_check_owner(self):
        """Every worker verification runs the complete check set; no claim hands checks to staging."""
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller._head()
        for kind in ("compiler", "audit", "lint"):
            diagnostic = {"kind": kind, "module": "TauCeti.A", "message": "finding"}
            self.controller._create_task(head, "repair", head["base"], [diagnostic], self.clock())
            task = self.controller.claim_task("worker", "admin-worker")
            self.assertNotIn("checks_owner", task.extra)
            self.controller.release_task(task.task_id, task.claim_token, "released")


class DeclarationNames(ControllerCase):
    def test_declaration_fetch_is_background_head_bound_retry_bounded_and_in_task(self):
        from tauceti_queue import declaration_names as dn

        head, _ = self.approve(101, {"TauCeti/A.lean": "theorem one : True := trivial\n"})
        record = dn.validate(
            dict(version=1, head=head, base=head, tested=head, complete=True, added={"TauCeti.A": ["one"]}), head
        )
        entered, release = threading.Event(), threading.Event()
        original = self.github.declaration_names

        def slow(repo, accepted):
            entered.set()
            release.wait(5)
            return record

        self.github.declaration_names = slow
        with self.controller._lock:
            self.assertFalse(self.controller._fetch_declaration_names(self.clock()))
        self.assertTrue(entered.wait(1))
        self.assertEqual(self.controller.store.row("inputs", {"number": 101})["declaration_names"], "{}")
        # Admission and sealing proceed while the read is blocked.
        self.controller.tick()
        self.assertEqual(self.controller.store.row("batches", {"state": "head"})["version"], 1)
        future = self.controller._declaration_fetches[head]
        release.set()
        future.result(timeout=2)
        with self.controller._lock:
            self.assertTrue(self.controller._fetch_declaration_names(self.clock()))
        self.assertEqual(
            loads(self.controller.store.row("inputs", {"number": 101})["declaration_names"], {})["head"], head
        )
        # New tasks include evidence fetched after insertion.
        batch = self.controller.store.row("batches", {"state": "head"})
        taskid = self.controller._create_task(
            batch, "repair", batch["base"], [{"kind": "compiler", "message": "boom"}], self.clock()
        )
        taskrow = self.controller.store.row("tasks", {"id": taskid})
        # Task serialization uses the input, independently of the task creation time.
        task = self.controller._task_record(taskrow, batch, 1, "token", self.clock() + 60)
        self.assertEqual(task.members[0].declaration_names, record)
        self.assertEqual(task.to_dict()["members"][0]["declaration_names"], record)
        self.github.declaration_names = original

    def test_declaration_fetch_bounds_inflight_and_records_unknown_once(self):
        heads = [self.approve(n, {f"A{n}.lean": "one\n"})[0] for n in (101, 102, 103)]
        release = threading.Event()

        def slow(_repo, _head):
            release.wait(5)
            return {"state": "unknown", "reason": "record_missing"}

        self.github.declaration_names = slow
        try:
            with self.controller._lock:
                self.controller._fetch_declaration_names(self.clock())
            self.assertEqual(set(self.controller._declaration_fetches), set(heads[:2]))
            with self.controller._lock:
                self.controller._fetch_declaration_names(self.clock())
            self.assertEqual(len(self.controller._declaration_fetches), 2)
            release.set()
            for f in list(self.controller._declaration_fetches.values()):
                f.result(timeout=2)
            with self.controller._lock:
                self.controller._fetch_declaration_names(self.clock())
            self.assertEqual(set(self.controller._declaration_fetches), {heads[2]})
            self.controller._declaration_fetches[heads[2]].result(timeout=2)
            with self.controller._lock:
                self.controller._fetch_declaration_names(self.clock())
            self.assertFalse(self.controller._declaration_fetches)
            self.assertTrue(all(r["declaration_fetch_attempts"] == 1 for r in self.controller.store.rows("inputs")))
        finally:
            release.set()

    def test_declaration_late_result_does_not_update_a_changed_revision(self):
        head, _ = self.approve(101, {"A.lean": "one\n"})
        with self.controller._lock:
            self.controller._fetch_declaration_names(self.clock())
        future = self.controller._declaration_fetches[head]
        future.result(timeout=2)
        self.controller.store.update("inputs", {"number": 101}, state="cancelled", head_sha="f" * 40)
        with self.controller._lock:
            self.assertFalse(self.controller._fetch_declaration_names(self.clock()))
        self.assertEqual(self.controller.store.row("inputs", {"number": 101})["declaration_names"], "{}")

    def test_declaration_transport_errors_retry_three_times_and_missing_once(self):
        head, _ = self.approve(101, {"A.lean": "one\n"})
        self.github.fail_next["declaration_names"] = 3
        for _attempt in range(3):
            with self.controller._lock:
                self.controller._fetch_declaration_names(self.clock())
            future = self.controller._declaration_fetches[head]
            with self.assertRaises(RuntimeError):
                future.result(timeout=2)
            with self.controller._lock:
                self.controller._fetch_declaration_names(self.clock())
            self.clock.advance(300)
        row = self.controller.store.row("inputs", {"number": 101})
        self.assertEqual(row["declaration_fetch_attempts"], 3)
        self.assertEqual(loads(row["declaration_names"], {})["reason"], "fetch_failed")
        with self.controller._lock:
            self.controller._fetch_declaration_names(self.clock())
        self.assertFalse(self.controller._declaration_fetches)


class Verdicts(ControllerCase):
    """The statuses Bors required on the staging commit, `build`, `bump-guard` and `scope`, decide an attempt together."""

    def observe(self, verdict):
        """Approve one PR, dispatch it, complete its run under `verdict` and let the controller observe the statuses."""
        self.github.ci_policy = lambda *_: (verdict, [])
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        self.github.complete_runs()
        for context in VERDICT_CONTEXTS:
            self.controller.handle_event("status", {"sha": self.github.runs[0].head_sha, "context": context})
        self.controller.tick()
        return self.controller.store.row("batches", {"id": head["id"]}), self.attempt(head)

    def attempt(self, head):
        return self.controller.store.row("ci_attempts", {"batch_id": head["id"]}, order="id DESC")

    def verdict_states(self):
        verdicts = self.controller.status()["head"]["ci"]["verdicts"]
        return {context: verdicts[context]["state"] for context in VERDICT_CONTEXTS}

    def test_all_three_verdicts_green_land_the_head(self):
        head, attempt = self.observe("pass")
        self.assertEqual(attempt["outcome"], "pass")
        verdicts = json.loads(attempt["verdicts"])
        self.assertEqual({c: v["state"] for c, v in verdicts.items()}, dict.fromkeys(VERDICT_CONTEXTS, "success"))
        self.assertTrue(all(v["bound"] for v in verdicts.values()))
        self.assertEqual(self.repo.main_sha(), head["tip"], "the promotion is drained in the same tick")
        self.assertEqual(head["state"], "landed")

    def test_a_red_scope_beside_a_green_build_is_a_source_failure_that_does_not_land(self):
        base = self.repo.main_sha()
        head, attempt = self.observe("scope-fail")
        self.assertEqual(attempt["outcome"], "source-failure")
        description = "restricted paths changed with no valid current bors scope approval"
        self.assertEqual(attempt["outcome_detail"], f"scope: {description}", "the status says why")
        self.assertEqual(
            json.loads(attempt["diagnostics"]),
            [
                {
                    "kind": "status",
                    "context": "scope",
                    "module": "",
                    "message": description,
                    "target_url": self.github.runs[0].to_candidate_run().html_url,
                }
            ],
            "the diagnostic carries the verdict and attributes it to no member",
        )
        self.controller.tick()
        self.assertEqual(self.repo.main_sha(), base, "a red scope is never fast-forwarded")
        self.assertEqual(self.controller.store.count("outbox", {"kind": "promote"}), 0)
        task = self.controller.store.row("tasks", {"batch_id": head["id"], "state": "open"})
        self.assertEqual(task["kind"], "repair")
        status = self.controller.status()
        json.dumps(status)
        self.assertEqual(status["head"]["stage"], "repair")
        self.assertEqual(self.verdict_states(), {"build": "success", "bump-guard": "success", "scope": "failure"})
        self.assertEqual(status["head"]["ci"]["verdicts"]["scope"]["description"], description)
        self.assertEqual(status["counters"].get("ci_source_failures"), 1)

    def test_a_red_bump_guard_beside_a_green_build_is_a_source_failure(self):
        head, attempt = self.observe("bump-guard-fail")
        self.assertEqual(attempt["outcome"], "source-failure")
        self.assertEqual(attempt["outcome_detail"], "bump-guard: Lake pin change failed the trusted bump validator")
        self.assertEqual(self.verdict_states(), {"build": "success", "bump-guard": "failure", "scope": "success"})
        self.assertEqual(
            self.controller.store.row("tasks", {"batch_id": head["id"], "state": "open"})["kind"], "repair"
        )

    def test_verified_build_retries_status_delivery_forever_without_rebuilding(self):
        head, attempt = self.observe("build-only")
        self.assertEqual(attempt["outcome"], "pending")
        self.assertIn("awaits delivery of bump-guard, scope", " ".join(self.controller.status()["reasons"]))
        self.assertEqual(len(self.github.dispatches), 1)
        for _ in range(9):
            self.clock.advance(LOG_GRACE_SECONDS + 1)
            self.controller.tick()
        current = self.attempt(head)
        self.assertEqual((current["id"], current["outcome"]), (attempt["id"], "pending"))
        self.assertEqual(len(self.github.dispatches), 1, "healthy source was never rebuilt")
        deliveries = [call for call in self.github.calls if call[0] == "retry_status_delivery"]
        self.assertGreaterEqual(len(deliveries), 7)
        # The durable same entry survives controller restart, then ordinary status
        # observation lands the original verified candidate when delivery recovers.
        self.assertEqual(self.controller.store.count("outbox", {"kind": "retry_status_delivery"}), 1)
        restarted = reopen_controller(self.root, self.github, self.repo, self.clock)
        self.addCleanup(restarted.store.close)
        build = self.github.statuses[(head["tip"], "build")]
        for context in ("scope", "bump-guard"):
            self.github.statuses[(head["tip"], context)] = build
        self.clock.advance(LOG_GRACE_SECONDS + 1)
        restarted.tick()
        self.assertEqual(self.repo.main_sha(), head["tip"])
        self.assertEqual(len(self.github.dispatches), 1)

    def test_reporting_dispatch_failure_remains_pending_in_the_existing_outbox(self):
        self.github.fail_next["retry_status_delivery"] = 6
        head, attempt = self.observe("build-only")
        for _ in range(9):
            self.clock.advance(3601)
            self.controller.tick()
        entry = self.controller.store.row("outbox", {"kind": "retry_status_delivery"})
        self.assertGreaterEqual(entry["attempts"], 7)
        self.assertEqual(self.attempt(head)["outcome"], "pending")
        self.assertEqual(len(self.github.dispatches), 1)

    def test_reporting_uses_the_observed_run_attempt_after_a_rerun(self):
        self.github.fail_next["retry_status_delivery"] = 1
        head, attempt = self.observe("build-only")
        run = self.github.runs[0]
        run.attempt = 2
        self.clock.advance(LOG_GRACE_SECONDS + 1)
        self.controller._observe_attempt(head, attempt, self.clock())
        before = len(self.github.calls)
        self.controller.tick()
        self.assertEqual([args[2] for name, args in self.github.calls[before:] if name == "retry_status_delivery"], [2])
        self.assertEqual(self.attempt(head)["id"], attempt["id"])
        self.assertEqual(len(self.github.dispatches), 1)

    def test_delayed_build_status_can_land_without_redispatch(self):
        head, attempt = self.observe("no-status")
        self.assertEqual(attempt["outcome"], "pending")
        self.assertEqual(attempt["needs_observation"], 0)
        self.assertIn("waiting for build status", " ".join(self.controller.status()["reasons"]))
        self.clock.advance(LOG_GRACE_SECONDS - 1)
        self.controller.tick()
        self.assertEqual(self.attempt(head)["outcome"], "pending")
        self.assertEqual(len(self.github.dispatches), 1)
        self.assertEqual(self.controller.store.count("tasks", {}), 0)
        run = self.github.runs[0]
        run.conclusion = "success"
        for context in VERDICT_CONTEXTS:
            self.github.post_status(head["tip"], "success", run.run_id, context=context)
            self.controller.handle_event("status", {"sha": head["tip"], "context": context})
        self.controller.tick()
        self.assertEqual(self.attempt(head)["outcome"], "pass")
        self.assertEqual(self.repo.main_sha(), head["tip"])
        self.assertEqual(len(self.github.dispatches), 1)

    def test_publication_grace_obeys_polling_interval_and_webhooks(self):
        head, attempt = self.observe("no-status")
        calls = len(self.github.calls)
        self.controller._observe_attempt(head, attempt, self.clock())
        self.assertEqual(len(self.github.calls), calls, "another tick alone must not repeat GitHub reads")
        self.controller.handle_event("status", {"sha": head["tip"], "context": "build"})
        attempt = self.attempt(head)
        self.controller._observe_attempt(head, attempt, self.clock())
        self.assertGreater(len(self.github.calls), calls, "a status webhook can observe promptly")

    def test_known_failed_publication_does_not_wait_for_grace(self):
        self.github.ci_policy = lambda *_: (
            "no-status",
            [{"kind": "infrastructure", "reason": "finalizer_failed", "message": "publication job failed"}],
        )
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        self.github.complete_runs()
        self.controller.tick()
        self.assertEqual(self.attempt(head)["outcome"], "infrastructure")
        self.assertEqual(self.controller.store.count("tasks", {}), 0)

    def test_import_header_failure_with_failed_finalizer_creates_repair(self):
        findings = diagnostics.parse_log(
            [
                "TauCeti/Probability/MarkovChain/ClosedClass.lean: missing project import TauCeti.Probability.Kernel.ClosedClass"
            ]
        )
        findings += diagnostics.infrastructure_findings(
            {"conclusion": "failure"}, [{"name": "finalize-merge-group-build", "conclusion": "failure"}]
        )
        self.github.ci_policy = lambda *_: ("fail", findings)
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        self.github.complete_runs()
        self.controller.tick()
        self.assertEqual(self.attempt(head)["outcome"], "source-failure")
        task = self.controller.store.row("tasks", {"batch_id": head["id"], "state": "open"})
        self.assertEqual(task["kind"], "repair")
        self.assertEqual(json.loads(task["diagnostics"]), findings[:1])
        self.assertEqual(len(self.github.dispatches), 1, "source errors must not consume infrastructure retries")

    def oom_findings(self, *located):
        return diagnostics.parse_log(
            [
                *located,
                "error: Lean process for /work/pr/TauCeti/A/B.lean was killed by signal 9 after 712s, likely out of memory",
                "Some required targets logged failures:",
                "- TauCeti.A.B",
                "error: build failed",
            ]
        )

    def test_lean_killed_out_of_memory_is_an_infrastructure_failure(self):
        self.github.ci_policy = lambda *_: ("fail", self.oom_findings())
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        self.github.complete_runs()
        self.controller.tick()
        self.assertEqual(self.attempt(head)["outcome"], "infrastructure")
        self.assertEqual(self.controller.store.count("tasks", {}), 0)

    def test_lean_killed_out_of_memory_beside_a_compiler_error_creates_repair(self):
        findings = self.oom_findings("TauCeti/C.lean:3:4: error: unknown identifier 'x'")
        self.github.ci_policy = lambda *_: ("fail", findings)
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        self.github.complete_runs()
        self.controller.tick()
        self.assertEqual(self.attempt(head)["outcome"], "source-failure")
        task = self.controller.store.row("tasks", {"batch_id": head["id"], "state": "open"})
        self.assertEqual(task["kind"], "repair")
        self.assertEqual(
            [(f["kind"], f["module"]) for f in json.loads(task["diagnostics"])], [("compiler", "TauCeti.C")]
        )

    def test_bound_failure_with_failed_finalizer_and_no_parsed_finding_creates_repair(self):
        # The finalizer exits 1 after posting build=failure; a bound failed status is a source verdict
        # even when no log line parses into a finding.
        findings = diagnostics.infrastructure_findings(
            {"conclusion": "failure"}, [{"name": "pr-build / finalize-merge-group-build", "conclusion": "failure"}]
        )
        self.github.ci_policy = lambda *_: ("fail", findings)
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        self.github.complete_runs()
        self.controller.tick()
        self.assertEqual(self.attempt(head)["outcome"], "source-failure")
        task = self.controller.store.row("tasks", {"batch_id": head["id"], "state": "open"})
        self.assertEqual(task["kind"], "repair")
        [finding] = json.loads(task["diagnostics"])
        self.assertEqual(finding["kind"], "status")
        self.assertEqual(len(self.github.dispatches), 1, "source errors must not consume infrastructure retries")

    def test_unlocated_repair_findings_are_read_again_once_per_parser_revision(self):
        # Batch 1560: the log's only failure was a line `parse_log` could not read then, so the repair
        # task's findings named no module. A controller whose parser reads it replaces them.
        finalizer = diagnostics.infrastructure_findings(
            {"conclusion": "failure"}, [{"name": "pr-build / finalize-merge-group-build", "conclusion": "failure"}]
        )
        self.github.ci_policy = lambda *_: ("fail", finalizer)
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        self.github.complete_runs()
        self.controller.tick()
        task = self.controller.store.row("tasks", {"batch_id": head["id"], "state": "open"})
        self.assertFalse(diagnostics.located(json.loads(task["diagnostics"])))
        context = {"kind": "admission_predictions", "records": [], "message": "context"}
        self.controller.store.update(
            "tasks", {"id": task["id"]}, diagnostics=json.dumps([*json.loads(task["diagnostics"]), context])
        )
        # The pass that created the task already read its run once, finding nothing new.
        self.assertEqual(
            self.controller._state("diagnostics_refreshed"), {str(task["id"]): {"revision": 1, "read": True}}
        )
        reads = [c for c in self.github.calls if c[0] == "read_run"]
        self.controller.tick()
        self.assertEqual(len([c for c in self.github.calls if c[0] == "read_run"]), len(reads))
        source = diagnostics.parse_log(
            ["pr/TauCeti/A/B.lean:166: forbidden library source token(s): macro; move tooling to scripts/"]
        )
        self.github.runs[-1].diagnostics = [*source, *finalizer]
        self.controller.tick()
        self.assertEqual(
            len([c for c in self.github.calls if c[0] == "read_run"]), len(reads), "once per parser revision"
        )
        state = self.controller._state("diagnostics_refreshed")
        self.controller._set_state(
            "diagnostics_refreshed", {k: dict(v, revision=0) for k, v in state.items()}
        )  # an older parser's record
        self.controller.tick()
        task = self.controller.store.row("tasks", {"id": task["id"]})
        self.assertEqual(task["state"], "open")
        self.assertEqual(json.loads(task["diagnostics"]), [*source, context])
        self.assertEqual(json.loads(self.attempt(head)["diagnostics"]), source)
        self.controller.tick()
        self.assertEqual(len([c for c in self.github.calls if c[0] == "read_run"]), len(reads) + 1)

    def test_incomplete_sandboxed_build_with_failed_finalizer_is_infrastructure(self):
        # The `sandboxed-build` runner was OOM-killed before its report step (attempt 278): the
        # finalizer posts a bound failed `build` saying the build did not complete, then exits 1.
        findings = diagnostics.infrastructure_findings(
            {"conclusion": "failure"}, [{"name": "finalize-merge-group-build", "conclusion": "failure"}]
        )
        self.github.ci_policy = lambda *_: ("incomplete", findings)
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        self.github.complete_runs()
        self.controller.tick()
        attempt = self.attempt(head)
        self.assertEqual(attempt["outcome"], "infrastructure")
        self.assertIn("did not complete", attempt["outcome_detail"])
        self.assertEqual(self.controller.store.count("tasks", {}), 0)
        self.github.ci_policy = lambda *_: ("pass", [])
        self.clock.advance(self.controller.setting("infrastructure_retry_backoff_seconds") + 1)
        self.controller.tick()
        self.assertEqual(len(self.github.dispatches), 2, "an incomplete build is re-dispatched")

    def test_identity_cut_off_without_findings_is_infrastructure(self):
        # Attempt 597: "Resolve PR head" timed out reading the train identity feed, so the report
        # step posted the identity cut-off with no build and no log finding. A source failure would
        # open a repair task with a finding that names no module; the build is retried instead.
        self.github.ci_policy = lambda *_: ("identity-cut-off", [])
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        self.github.complete_runs()
        self.controller.tick()
        attempt = self.attempt(head)
        self.assertEqual(attempt["outcome"], "infrastructure")
        self.assertIn("tested H/B/T identity missing or invalid", attempt["outcome_detail"])
        self.assertEqual(self.controller.store.count("tasks", {}), 0)
        self.github.ci_policy = lambda *_: ("pass", [])
        self.clock.advance(self.controller.setting("infrastructure_retry_backoff_seconds") + 1)
        self.controller.tick()
        self.assertEqual(len(self.github.dispatches), 2, "an identity cut-off is re-dispatched")

    def not_built(self, statuses, findings=()):
        """A staging run whose report step posted `statuses` instead of building; its attempt."""
        self.github.not_built_statuses = statuses
        self.github.ci_policy = lambda *_: ("not-built", list(findings))
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        self.github.complete_runs()
        self.controller.tick()
        return head, self.attempt(head)

    def assert_not_built_is_retried(self, statuses):
        head, attempt = self.not_built(statuses)
        self.assertEqual(attempt["outcome"], "infrastructure")
        self.assertIn(statuses["build"][1], attempt["outcome_detail"])
        self.assertEqual(self.controller.store.count("tasks", {}), 0)
        self.github.ci_policy = lambda *_: ("pass", [])
        self.clock.advance(self.controller.setting("infrastructure_retry_backoff_seconds") + 1)
        self.controller.tick()
        self.assertEqual(len(self.github.dispatches), 2, "a build that never ran is re-dispatched")

    def test_failed_source_fetch_is_infrastructure(self):
        self.assert_not_built_is_retried(
            {"build": ("failure", "build not run \u2014 complete source fetch failed; re-run pr-build")}
        )

    def test_failed_runner_setup_is_infrastructure(self):
        self.assert_not_built_is_retried(
            {"build": ("failure", "build not run \u2014 runner setup failed (Lean toolchain install)")}
        )

    def test_failed_frozen_integration_record_is_infrastructure(self):
        self.assert_not_built_is_retried(
            {"build": ("failure", "build not run \u2014 integration preparation failed; see H/B diagnostics in run")}
        )

    def test_identity_cut_off_with_repair_outputs_state_is_infrastructure(self):
        self.assert_not_built_is_retried(
            {
                "build": (
                    "failure",
                    "build not run \u2014 tested H/B/T identity missing or invalid; reused 3 repair outputs",
                )
            }
        )

    def test_incomplete_scope_checks_are_infrastructure(self):
        # "Resolve PR head" or the scope guard could not read the candidate's identity or diff: the
        # report step points at the scope check, which says the checks themselves did not complete.
        self.assert_not_built_is_retried(
            {
                "build": ("failure", "build not run \u2014 see the scope check"),
                "scope": ("failure", "trusted scope guard did not complete \u2014 re-run pr-build"),
            }
        )

    def test_unmeasured_diff_is_infrastructure(self):
        self.assert_not_built_is_retried(
            {
                "build": ("failure", "build not run \u2014 see the scope check"),
                "scope": ("failure", "could not measure the PR diff from local Git objects \u2014 re-run pr-build"),
            }
        )

    def test_incomplete_dot_notation_lint_stays_source_failure(self):
        # The report step names the interrupted lint ahead of a failed build, audit or shim check whose
        # output the log parser may not recognise, so the description does not say nothing was judged.
        head, attempt = self.not_built(
            {"build": ("failure", "dot-notation lint did not complete; re-run pr-build; no repair outputs")}
        )
        self.assertEqual(attempt["outcome"], "source-failure")

    def test_bump_rejection_decides_when_the_scope_status_never_arrives(self):
        head, attempt = self.not_built(
            {
                "build": ("failure", "build not run \u2014 see the scope check"),
                "bump-guard": ("failure", "Lake pin change is not a validated forward bump \u2014 needs human review"),
                "scope": None,
            }
        )
        self.clock.advance(LOG_GRACE_SECONDS + 1)
        self.controller.tick()
        self.assertEqual(self.attempt(head)["outcome"], "source-failure")

    def test_generic_incomplete_scope_checks_stay_source_failure(self):
        # The report step posts this for any INFRA flag, an empty diff or an unlistable file name too.
        head, attempt = self.not_built(
            {
                "build": ("failure", "build not run \u2014 see the scope check"),
                "scope": (
                    "failure",
                    "trusted scope/config checks did not complete \u2014 see the run; human review may be required",
                ),
            }
        )
        self.assertEqual(attempt["outcome"], "source-failure")

    def test_scope_check_waits_for_a_late_scope_rejection(self):
        # `build` is posted before `scope`: the attempt waits for the verdict it points at.
        head, attempt = self.not_built(
            {"build": ("failure", "build not run \u2014 see the scope check"), "scope": None}
        )
        self.assertEqual(attempt["outcome"], "pending")
        self.assertEqual(self.controller.store.count("tasks", {}), 0)
        build = self.github.statuses[(attempt["head_sha"], "build")]
        self.github.statuses[(attempt["head_sha"], "scope")] = dataclasses.replace(
            build, description="Lake pin change failed the trusted bump validator"
        )
        self.clock.advance(self.controller.setting("polling_interval_seconds") + 1)
        self.controller.tick()
        self.assertEqual(self.attempt(head)["outcome"], "source-failure")

    def test_scope_check_without_scope_status_after_grace_is_infrastructure(self):
        head, attempt = self.not_built(
            {"build": ("failure", "build not run \u2014 see the scope check"), "scope": None}
        )
        self.assertEqual(attempt["outcome"], "pending")
        self.clock.advance(LOG_GRACE_SECONDS + 1)
        self.controller.tick()
        self.assertEqual(self.attempt(head)["outcome"], "infrastructure")
        self.assertEqual(self.controller.store.count("tasks", {}), 0)

    def test_scope_check_without_scope_status_but_with_log_finding_stays_source_failure(self):
        # No scope status ever arrives, but the failed job's log names a source finding: that still
        # decides, so a rejected candidate is repaired rather than retried.
        findings = diagnostics.parse_log(["TauCeti/A.lean:1:0: error: unknown identifier 'x'"])
        head, attempt = self.not_built(
            {"build": ("failure", "build not run \u2014 see the scope check"), "scope": None}, findings
        )
        self.assertEqual(attempt["outcome"], "pending")
        self.clock.advance(LOG_GRACE_SECONDS + 1)
        self.controller.tick()
        self.assertEqual(self.attempt(head)["outcome"], "source-failure")

    def test_scope_rejection_with_unreadable_log_stays_source_failure(self):
        head, attempt = self.not_built(
            {
                "build": ("failure", "build not run \u2014 see the scope check"),
                "scope": ("failure", "Lake pin change failed the trusted bump validator"),
            },
            [{"kind": "infrastructure", "reason": "log_unavailable", "message": "log not published"}],
        )
        self.clock.advance(LOG_GRACE_SECONDS + 1)
        self.controller.tick()
        self.assertEqual(self.attempt(head)["outcome"], "source-failure")

    def test_refused_lake_configuration_with_unreadable_log_stays_source_failure(self):
        head, attempt = self.not_built(
            {"build": ("failure", "build not run \u2014 candidate Lake configuration failed trusted attestation")},
            [{"kind": "infrastructure", "reason": "log_unavailable", "message": "log not published"}],
        )
        self.clock.advance(LOG_GRACE_SECONDS + 1)
        self.controller.tick()
        self.assertEqual(self.attempt(head)["outcome"], "source-failure")

    def test_incomplete_dot_notation_lint_with_compiler_finding_stays_source_failure(self):
        # A queue batch builds on past a lint that could not run; the build's own finding decides.
        findings = diagnostics.parse_log(["TauCeti/A.lean:1:0: error: unknown identifier 'x'"])
        head, attempt = self.not_built(
            {"build": ("failure", "dot-notation lint did not complete; re-run pr-build; no repair outputs")}, findings
        )
        self.assertEqual(attempt["outcome"], "source-failure")
        self.assertEqual(self.controller.store.row("tasks", {"batch_id": head["id"]})["kind"], "repair")

    def test_scope_check_with_red_bump_validator_stays_source_failure(self):
        # The scope check did complete and rejected the source's Lake pin change.
        head, attempt = self.not_built(
            {
                "build": ("failure", "build not run \u2014 see the scope check"),
                "scope": ("failure", "Lake pin change failed the trusted bump validator"),
            }
        )
        self.assertEqual(attempt["outcome"], "source-failure")

    def test_failed_build_verdict_with_compiler_finding_stays_source_failure(self):
        # The same failed finalizer, but the build reported its own verdict: a source failure.
        findings = diagnostics.parse_log(["TauCeti/A.lean:1:0: error: unknown identifier 'x'"])
        self.assertEqual(findings[0]["kind"], "compiler")
        findings += diagnostics.infrastructure_findings(
            {"conclusion": "failure"}, [{"name": "finalize-merge-group-build", "conclusion": "failure"}]
        )
        self.github.ci_policy = lambda *_: ("fail", findings)
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        self.github.complete_runs()
        self.controller.tick()
        self.assertEqual(self.attempt(head)["outcome"], "source-failure")
        self.assertEqual(self.controller.store.row("tasks", {"batch_id": head["id"]})["kind"], "repair")

    def test_dependency_audit_collision_with_failed_finalizer_creates_repair(self):
        findings = diagnostics.parse_log(
            [
                "audit-driver: import TauCeti.Topology.Algebra.Algebra.Unitization failed, environment already "
                "contains 'Unitization.continuous_iff' from Mathlib.Analysis.Normed.Algebra.Unitization"
            ]
        )
        findings += diagnostics.infrastructure_findings(
            {"conclusion": "failure"}, [{"name": "finalize-merge-group-build", "conclusion": "failure"}]
        )
        self.github.ci_policy = lambda *_: ("fail", findings)
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        self.github.complete_runs()
        self.controller.tick()
        self.assertEqual(self.attempt(head)["outcome"], "source-failure")
        task = self.controller.store.row("tasks", {"batch_id": head["id"], "state": "open"})
        self.assertEqual(json.loads(task["diagnostics"]), findings[:1])
        self.assertEqual(len(self.github.dispatches), 1)

    def test_bound_failure_with_another_infrastructure_finding_stays_infrastructure(self):
        findings = diagnostics.infrastructure_findings(
            {"conclusion": "failure"},
            [
                {"name": "sandboxed-build", "conclusion": "timed_out"},
                {"name": "finalize-merge-group-build", "conclusion": "failure"},
            ],
        )
        self.github.ci_policy = lambda *_: ("fail", findings)
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        self.github.complete_runs()
        self.controller.tick()
        self.assertEqual(self.attempt(head)["outcome"], "infrastructure")
        self.assertEqual(self.controller.store.count("tasks", {}), 0)

    def test_an_unrelated_cancelled_job_does_not_skip_publication_grace(self):
        self.github.ci_policy = lambda *_: (
            "no-status",
            [{"kind": "infrastructure", "reason": "cancelled", "job": "sandboxed-build", "message": "cancelled"}],
        )
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        self.github.complete_runs()
        self.controller.tick()
        self.assertEqual(self.attempt(head)["outcome"], "pending", "the always-run finalizer can still publish")

    def test_later_updated_completion_timestamp_does_not_extend_grace(self):
        head, attempt = self.observe("no-status")
        completed_at = attempt["run_completed_at"]
        self.clock.advance(LOG_GRACE_SECONDS)
        self.github.runs[0].completed_at = self.clock()
        self.controller.tick()
        self.assertEqual(self.attempt(head)["outcome"], "infrastructure")
        self.assertEqual(self.attempt(head)["run_completed_at"], completed_at)

    def test_new_run_attempt_does_not_inherit_the_previous_completion_time(self):
        head, _ = self.observe("no-status")
        self.clock.advance(LOG_GRACE_SECONDS)
        self.github.runs[0].attempt += 1
        self.github.runs[0].completed_at = None
        self.controller.tick()
        self.assertEqual(self.attempt(head)["outcome"], "pending")
        self.assertEqual(self.attempt(head)["run_completed_at"], self.clock())

    def test_unbound_and_pending_build_statuses_do_not_reset_the_publication_grace(self):
        head, attempt = self.observe("no-status")
        for delay, state, run_id in (
            (LOG_GRACE_SECONDS - 1, "success", "another-run"),
            (1, "pending", self.github.runs[0].run_id),
        ):
            self.clock.advance(delay)
            self.github.post_status(head["tip"], state, run_id)
            self.controller.handle_event("status", {"sha": head["tip"], "context": "build"})
            self.controller.tick()
            attempt = self.attempt(head)
            self.assertEqual(attempt["outcome"], "pending" if delay > 1 else "infrastructure")
        self.assertIn("missing-status", attempt["outcome_detail"])
        self.assertNotEqual(self.repo.main_sha(), head["tip"])
        self.assertEqual(len(self.github.dispatches), 1)

    def test_late_bound_failure_keeps_its_source_diagnostics(self):
        finding = {"kind": "compiler", "module": "TauCeti.A", "message": "source error"}
        self.github.ci_policy = lambda *_: ("fail", [finding])
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        self.github.complete_runs()
        status = self.github.statuses.pop((head["tip"], "build"))
        self.controller.tick()
        self.assertEqual(self.attempt(head)["outcome"], "pending")
        self.clock.advance(60)
        self.github.statuses[(head["tip"], "build")] = status
        self.controller.handle_event("status", {"sha": head["tip"], "context": "build"})
        self.controller.tick()
        self.assertEqual(self.attempt(head)["outcome"], "source-failure")
        self.assertEqual(json.loads(self.attempt(head)["diagnostics"]), [finding])
        self.assertEqual(self.controller.store.row("tasks", {"batch_id": head["id"]})["kind"], "repair")
        self.assertEqual(len(self.github.dispatches), 1)
        self.assertNotEqual(self.repo.main_sha(), head["tip"])

    def test_missing_completion_time_uses_persisted_first_completed_observation(self):
        self.github.ci_policy = lambda *_: ("no-status", [])
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        self.github.complete_runs()
        self.github.runs[0].completed_at = None
        self.controller.tick()
        observed_at = self.clock()
        self.assertEqual(self.attempt(head)["run_completed_at"], observed_at)
        self.controller.store.close()
        self.controller = reopen_controller(self.root, self.github, self.repo, self.clock)
        self.addCleanup(self.controller.store.close)
        self.clock.advance(LOG_GRACE_SECONDS)
        self.controller.tick()
        self.assertEqual(self.attempt(head)["outcome"], "infrastructure")
        self.assertEqual(self.attempt(head)["run_completed_at"], observed_at)


class Settings(ControllerCase):
    def test_defaults_and_validation(self):
        self.assertEqual(self.controller.setting("insertion_age_window"), 16)
        self.assertEqual(self.controller.setting("repair_concurrency"), 1)
        self.assertEqual(self.controller.setting("stall_interval_seconds"), 900)
        self.assertTrue(self.controller.setting("publication_enabled"), "the fixture enables publication")
        self.assertFalse(DEFAULT_SETTINGS["publication_enabled"])
        self.controller.set_setting("repair_concurrency", 2, "kim")
        self.assertEqual(self.controller.status()["settings"]["repair_concurrency"], 2)
        for key, value in (
            ("repair_concurrency", -1),
            ("repair_concurrency", True),
            ("publication_enabled", 1),
            ("membership_label", 3),
        ):
            with self.assertRaises(ControllerError):
                self.controller.set_setting(key, value, "kim")
        with self.assertRaises(ControllerError):
            self.controller.setting("nope")
        entry = self.controller.store.journal_entries("setting")[-1]
        self.assertEqual((entry["detail"]["key"], entry["detail"]["actor"]), ("repair_concurrency", "kim"))

    def setting_rows(self, key):
        return [e for e in self.controller.store.journal_entries("setting") if e["detail"]["key"] == key]

    def test_configuration_seeds_an_empty_store(self):
        self.assertIsNone(self.controller.store.setting_record("repair_concurrency"))
        self.assertTrue(self.controller.seed_setting("repair_concurrency", 3))
        record = self.controller.store.setting_record("repair_concurrency")
        self.assertEqual((record["value"], record["actor"]), (3, "configuration"))
        self.assertEqual(self.controller.setting("repair_concurrency"), 3)
        # A seed equal to the default records its provenance without a journal row.
        self.assertTrue(self.controller.seed_setting("stall_interval_seconds", 900))
        self.assertEqual(self.controller.store.setting_record("stall_interval_seconds")["actor"], "configuration")
        self.assertEqual(self.setting_rows("stall_interval_seconds"), [])
        with self.assertRaises(ControllerError):
            self.controller.seed_setting("nope", 1)

    def test_configuration_never_overwrites_an_operator_value(self):
        self.controller.seed_setting("repair_concurrency", 1)
        self.controller.set_setting("repair_concurrency", 2, "kim-em")
        rows = len(self.setting_rows("repair_concurrency"))
        for _ in range(3):
            self.assertFalse(self.controller.seed_setting("repair_concurrency", 1))
            self.assertFalse(self.controller.seed_setting("repair_concurrency", 4))
        record = self.controller.store.setting_record("repair_concurrency")
        self.assertEqual((record["value"], record["actor"]), (2, "kim-em"))
        self.assertEqual(len(self.setting_rows("repair_concurrency")), rows)
        # An operator choosing the value a seed already holds also takes ownership of it.
        self.controller.seed_setting("insertion_age_window", 16)
        self.controller.set_setting("insertion_age_window", 16, "kim-em")
        self.assertEqual(self.controller.store.setting_record("insertion_age_window")["actor"], "kim-em")
        self.assertFalse(self.controller.seed_setting("insertion_age_window", 8))
        self.assertEqual(self.controller.setting("insertion_age_window"), 16)

    def test_configuration_overwrites_its_own_stale_seed(self):
        self.controller.seed_setting("repair_concurrency", 1)
        self.assertFalse(self.controller.seed_setting("repair_concurrency", 1))
        self.assertTrue(self.controller.seed_setting("repair_concurrency", 2))
        record = self.controller.store.setting_record("repair_concurrency")
        self.assertEqual((record["value"], record["actor"]), (2, "configuration"))
        [entry] = self.setting_rows("repair_concurrency")
        self.assertEqual(entry["detail"], {"key": "repair_concurrency", "value": 2, "actor": "configuration"})

    def test_unchanged_value_is_not_journaled_and_does_not_wake(self):
        self.controller.set_setting("repair_concurrency", 2, "kim-em")
        rows = len(self.controller.store.journal_entries("setting"))
        wake = self.controller.wake_event()
        wake.clear()
        for actor in ("kim-em", "configuration", "someone-else"):
            self.controller.set_setting("repair_concurrency", 2, actor)
        self.controller.set_setting("publication_enabled", True, "operator")
        self.assertFalse(wake.is_set())
        self.assertEqual(len(self.controller.store.journal_entries("setting")), rows)
        self.assertEqual(self.controller.store.setting_record("repair_concurrency")["actor"], "kim-em")
        self.controller.set_setting("repair_concurrency", 3, "kim-em")
        self.assertTrue(wake.is_set())
        self.assertEqual(len(self.controller.store.journal_entries("setting")), rows + 1)

    def test_canonical_branch_is_discovered_from_the_clone(self):
        self.assertEqual(self.controller.canonical_branch, "main")


class Approvals(ControllerCase):
    def test_approval_records_the_input_and_retains_the_head(self):
        head, result = self.approve(101, {"A.lean": "a\n"}, title="Add A", body="Adds A.", author="bob")
        self.assertEqual(result["reason"], "approved")
        row = result["input"]
        self.assertEqual(
            (row["title"], row["description"], row["author"], row["reviewer"]), ("Add A", "Adds A.", "bob", "reviewer")
        )
        self.assertEqual(row["retained_ref"], f"refs/tauceti-queue/inputs/101/{head}")
        self.assertTrue(chain.object_exists(self.repo.clone, head))
        self.controller.tick()
        self.assertEqual(self.repo.rev_parse(row["retained_ref"]), head, "retained on GitHub through the outbox")

    def test_approval_refusals(self):
        head = self.github.create_pr(101, {"A.lean": "a\n"}, labels=["stacked-pr"])
        self.assertEqual(
            self.controller.approve(PROJECT, 101, head, "r"),
            {"accepted": False, "reason": "blocked-label: stacked-pr", "input": None},
            "a PR carrying one of Bors's block labels is refused, as Bors refused it",
        )
        self.github.labels[101] = {"Hold", "stacked-pr"}
        self.assertEqual(self.controller.approve(PROJECT, 101, head, "r")["reason"], "blocked-label: hold, stacked-pr")
        self.github.labels[101] = set()
        self.assertEqual(self.controller.approve(PROJECT, 101, "0" * 40, "r")["reason"], "head-mismatch")
        self.github.prs[101]["draft"] = True
        self.assertEqual(self.controller.approve(PROJECT, 101, head, "r")["reason"], "draft")
        self.github.prs[101]["draft"] = False
        self.github.prs[101]["state"] = "closed"
        self.assertEqual(self.controller.approve(PROJECT, 101, head, "r")["reason"], "closed")
        self.github.prs[101]["state"] = "open"
        self.github.prs[101]["base_ref"] = "release"
        self.assertEqual(self.controller.approve(PROJECT, 101, head, "r")["reason"], "base-branch")
        with self.assertRaises(ControllerError):
            self.controller.approve("other/repo", 101, head, "r")
        self.assertEqual(self.controller.store.count("inputs"), 0)

    def test_new_head_supersedes_a_waiting_approval_and_import_keeps_original_age(self):
        head, _ = self.approve(101, {"A.lean": "a\n"})
        new_head = self.github.push_pr(101, {"A.lean": "a2\n"})
        result = self.controller.approve(PROJECT, 101, new_head, "reviewer", priority=5, approved_at=1_700_000_000.0)
        self.assertEqual(result["reason"], "approved")
        rows = self.controller.inputs()
        self.assertEqual([(r["head_sha"], r["state"]) for r in rows], [(head, "cancelled"), (new_head, "waiting")])
        self.assertEqual(rows[0]["reason"], "superseded-by-new-approval")
        self.assertEqual((rows[1]["priority"], rows[1]["approved_at"]), (5, 1_700_000_000.0))
        self.assertEqual(self.controller.set_priority(PROJECT, 101, 9)["priority"], 9)
        self.assertEqual(self.controller.set_priority(PROJECT, 404, 9)["changed"], False)

    def test_waiting_inputs_react_to_events_and_members_do_not(self):
        head, _ = self.approve(101, {"A.lean": "a\n"})
        self.controller.handle_event(
            "pull_request",
            {"action": "synchronize", "number": 101, "pull_request": {"number": 101, "head": {"sha": "f" * 40}}},
        )
        self.assertEqual(self.controller.inputs()[0]["reason"], "head-changed")
        self.approve(102, {"B.lean": "b\n"})
        self.controller.handle_event(
            "pull_request", {"action": "converted_to_draft", "number": 102, "pull_request": {"number": 102}}
        )
        self.assertEqual(self.controller.inputs()[1]["reason"], "draft")
        self.approve(103, {"C.lean": "c\n"})
        self.controller.handle_event(
            "pull_request", {"action": "closed", "number": 103, "pull_request": {"number": 103, "merged": True}}
        )
        self.assertEqual(self.controller.inputs()[2]["reason"], "merged-externally")
        self.approve(104, {"D.lean": "d\n"})
        self.controller.tick()
        self.controller.handle_event(
            "pull_request", {"action": "closed", "number": 104, "pull_request": {"number": 104}}
        )
        self.assertEqual(self.controller.inputs()[3]["state"], "inserted")
        self.controller.handle_event("issue_comment", {"action": "created"})
        self.assertEqual(self.controller.store.count("journal", {"kind": "event"}), 5)

    def test_externally_landed_waiting_input_is_withdrawn_on_the_canonical_advance(self):
        head, _ = self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()  # inserted, sealed, dispatched: a member now
        head2, _ = self.approve(102, {"B.lean": "b\n"})
        self.controller.tick()  # 102 is in the open batch
        head3, _ = self.approve(103, {"C.lean": "c\n"})
        # An admin lands 103's content with its Source-PR trailer directly on main.
        member = chain.Member(PROJECT, 103, head3, title="Change 103")
        self.controller.github.fetch_refs(PROJECT, [head3])
        built = chain.build(self.repo.clone, self.repo.main_sha(), [member], chain_id="admin")
        self.github.update_ref(PROJECT, "refs/heads/main", built.tip)
        self.controller.tick()
        states = {r["number"]: (r["state"], r["reason"]) for r in self.controller.inputs()}
        self.assertEqual(states[103], ("cancelled", "landed-externally"))
        self.assertEqual(states[102][0], "inserted", "members are kept")


class Draw(ControllerCase):
    def test_draw_is_random_inside_the_window_and_bounded(self):
        rows = [
            {"id": n, "number": n, "urgent": 0, "priority": 0, "approved_at": n, "passes_waited": 0}
            for n in range(1, 30)
        ]
        self.controller.set_setting("insertion_age_window", 4, "t")
        seen = set()
        for _ in range(50):
            seen.add(self.controller._draw(rows)["id"])
        self.assertEqual(seen, {1, 2, 3, 4})
        rows[2]["passes_waited"] = 4
        self.assertEqual(self.controller._draw(rows)["id"], 3, "an input that waited the window's passes is drawn")
        rows[1]["passes_waited"] = 4
        self.assertEqual(self.controller._draw(rows)["id"], 2, "the oldest overdue first")
        rows[10]["urgent"] = 1
        self.assertEqual(
            self.controller._draw(sorted(rows, key=lambda r: (-r["urgent"], r["approved_at"])))["id"],
            11,
            "urgent first",
        )


class Republication(ControllerCase):
    """Refs retained while publication was disabled reach GitHub once it is enabled, each pushed once."""

    def retained_pushes(self):
        pushes = []
        for name, args in self.github.calls:
            if name == "update_ref" and args[0].startswith("refs/tauceti-queue/"):
                pushes.append(args)
            elif name == "update_refs":
                pushes.extend(update for update in args[0] if update[0].startswith("refs/tauceti-queue/"))
        return pushes

    def retain_entries(self):
        return self.controller.store.rows("outbox", {"kind": "retain_ref"}, order="id")

    def test_refs_retained_in_shadow_mode_are_published_once_at_cutover(self):
        self.controller.set_setting("publication_enabled", False, "operator")
        heads = {}
        for number in (101, 102):
            heads[number], _ = self.approve(number, {f"Pr{number}.lean": "x\n"})
        self.controller.tick()  # 101 and 102 inserted and sealed as the head; nothing dispatched
        head = self.controller.store.row("batches", {"state": "head"})
        heads[103], _ = self.approve(103, {"Pr103.lean": "x\n"})
        self.controller.tick()  # 103 goes into the open batch behind the head
        open_batch = self.controller.store.row("batches", {"state": "open"})
        self.assertEqual(sorted(m["number"] for m in self.controller.members(head["id"])), [101, 102])
        self.assertEqual([m["number"] for m in self.controller.members(open_batch["id"])], [103])
        self.assertEqual(self.retained_pushes(), [], "shadow mode pushes nothing")
        self.assertEqual(self.retain_entries(), [], "shadow mode enqueues nothing")
        expected = {
            (self.controller.batch_ref(head["id"], head["version"]), head["tip"]),
            (self.controller.batch_ref(open_batch["id"], open_batch["version"]), open_batch["tip"]),
            *((self.controller.input_ref(n, sha), sha) for n, sha in heads.items()),
        }
        for ref, sha in expected:
            self.assertEqual(chain.resolve_commit(self.controller.clone, ref), sha, "retained locally")

        self.controller.set_setting("publication_enabled", True, "operator")
        self.assertEqual(
            {(json.loads(e["payload"])["ref"], json.loads(e["payload"])["sha"]) for e in self.retain_entries()},
            expected,
            "switching publication on enqueues every missing ref",
        )
        self.controller.tick()
        pushes = self.retained_pushes()
        self.assertEqual(sorted(pushes), sorted(expected), "every ref is pushed exactly once")
        for ref, sha in expected:
            self.assertEqual(self.repo.rev_parse(ref), sha, "the ref is on GitHub")
        self.assertEqual({e["state"] for e in self.retain_entries()}, {"done"})
        self.assertEqual(
            self.controller.store.count("ci_attempts", {"batch_id": head["id"]}), 1, "the head was dispatched"
        )
        self.assertEqual(self.controller.store.count("journal", {"kind": "republish"}), 1)

        entries = len(self.controller.store.rows("outbox"))
        self.controller.tick()
        self.assertEqual(len(self.controller.store.rows("outbox")), entries, "a second pass enqueues nothing")
        self.assertEqual(self.retained_pushes(), pushes, "and pushes nothing")

    def test_restart_republishes_and_dispatch_pushes_a_published_batch_ref_once(self):
        self.controller.set_setting("publication_enabled", False, "operator")
        head_sha, _ = self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        self.controller.store.set_setting("publication_enabled", True, "configuration", self.clock())
        recovered = self.controller.recover()
        self.assertEqual(recovered["republished_refs"], 2)
        self.assertEqual(recovered["outbox_pending"], 2)
        self.controller.tick()
        batch_ref = self.controller.batch_ref(head["id"], head["version"])
        self.assertEqual(
            sorted(self.retained_pushes()),
            sorted([(batch_ref, head["tip"]), (self.controller.input_ref(101, head_sha), head_sha)]),
        )
        self.assertEqual(self.controller.store.count("ci_attempts", {"batch_id": head["id"]}), 1)
        self.assertEqual(self.controller.recover()["republished_refs"], 0)


# The `ci_attempts` table as created before `repair_outputs_revs` was declared.
PRE_REPAIR_OUTPUTS_CI_ATTEMPTS = """
CREATE TABLE ci_attempts (
    id INTEGER PRIMARY KEY,
    batch_id INTEGER NOT NULL,
    batch_version INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    base_ref TEXT NOT NULL,
    dispatch_id TEXT NOT NULL DEFAULT '',
    dispatched_at REAL NOT NULL,
    run_id TEXT,
    run_attempt INTEGER,
    run_status TEXT NOT NULL DEFAULT '',
    run_conclusion TEXT,
    run_created_at REAL,
    run_started_at REAL,
    run_completed_at REAL,
    run_updated_at REAL,
    runner_name TEXT,
    runner_labels TEXT NOT NULL DEFAULT '[]',
    host TEXT,
    phases TEXT NOT NULL DEFAULT '[]',
    html_url TEXT NOT NULL DEFAULT '',
    last_progress_at REAL,
    last_observed_at REAL,
    outcome TEXT NOT NULL DEFAULT 'pending',
    outcome_detail TEXT NOT NULL DEFAULT '',
    diagnostics TEXT NOT NULL DEFAULT '[]',
    infrastructure_retry INTEGER NOT NULL DEFAULT 0,
    needs_observation INTEGER NOT NULL DEFAULT 1,
    verdicts TEXT NOT NULL DEFAULT '{}'
);
"""

# Columns declared on `ci_attempts` for runs the controller cancels.
CANCEL_COLUMNS = ("cancelled_at", "cancelled_by", "cancel_reason", "cancel_result")
# The early-staging columns (decisions 199 B and 200).
EARLY_COLUMNS = ("early", "generation", "dispatch_kind")

# Columns declared on `batches` and `tasks` after those tables existed.
PRE_REBASED_CHAIN_COLUMNS = (("batches", "pre_rebase_prepared"), ("tasks", "pre_rebase_source"))


class OlderStore(ControllerCase):
    def test_older_tables_gain_their_declared_columns_and_status_reads_the_existing_attempt(self):
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        attempt = self.controller.store.row("ci_attempts", {"batch_id": head["id"]})
        self.controller.store.close()
        # Rebuild `ci_attempts` at the older schema, keeping the dispatched attempt.
        connection = sqlite3.connect(str(self.root / "queue.sqlite"))
        columns = [row[1] for row in connection.execute("PRAGMA table_info(ci_attempts)")]
        for column in (
            "repair_outputs_revs",
            "request_id",
            "dispatch_state",
            "dispatch_error",
            "sent_at",
            "dispatch_retry_at",
            "dispatch_retryable",
            "dispatch_failures",
            *CANCEL_COLUMNS,
            *EARLY_COLUMNS,
        ):
            columns.remove(column)
        listed = ", ".join(columns)
        connection.executescript(
            "ALTER TABLE ci_attempts RENAME TO ci_attempts_current;"
            + PRE_REPAIR_OUTPUTS_CI_ATTEMPTS
            + f"INSERT INTO ci_attempts ({listed}) SELECT {listed} FROM ci_attempts_current;"
            + "DROP TABLE ci_attempts_current;"
        )
        # And `batches` and `tasks` as created before their pre-rebased chain columns were declared.
        for table, column in PRE_REBASED_CHAIN_COLUMNS:
            connection.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        connection.close()
        restarted = reopen_controller(self.root, self.github, self.repo, self.clock)
        self.addCleanup(restarted.store.close)
        present = {row["name"] for row in restarted.store.execute("PRAGMA table_info(ci_attempts)")}
        for column in (
            "repair_outputs_revs",
            "request_id",
            "dispatch_state",
            "dispatch_error",
            "sent_at",
            "dispatch_retry_at",
            "dispatch_retryable",
            "dispatch_failures",
            *CANCEL_COLUMNS,
            *EARLY_COLUMNS,
        ):
            self.assertIn(column, present)
        for table, column in PRE_REBASED_CHAIN_COLUMNS:
            present = {row["name"] for row in restarted.store.execute(f"PRAGMA table_info({table})")}
            self.assertIn(column, present, table)
        ci = restarted.status()["head"]["ci"]
        self.assertEqual(ci["attempt_id"], attempt["id"])
        self.assertEqual(ci["repair_outputs_revs"], [])
        self.assertEqual(restarted.status()["head"]["cancelled_runs"], [])


class Dispatch(ControllerCase):
    def test_a_head_without_history_sends_only_its_base_as_output_candidate(self):
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        payload = self.github.dispatches[-1]["client_payload"]
        self.assertEqual(payload["repair_outputs_revs"], [head["base"]])
        ci = self.controller.status()["head"]["ci"]
        self.assertEqual(ci["repair_outputs_revs"], [head["base"]])

    def test_a_rebased_head_sends_its_previous_tip_first_then_the_base(self):
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        before = self.controller.store.row("batches", {"state": "head"})
        canonical = self.repo.advance_main({"Z.lean": "z\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        self.assertEqual((head["version"], head["base"]), (before["version"] + 1, canonical))
        self.assertNotEqual(head["tip"], before["tip"])
        self.assertEqual(self.github.dispatches[-1]["client_payload"]["head_sha"], head["tip"])
        revs = self.github.dispatches[-1]["client_payload"]["repair_outputs_revs"]
        self.assertEqual(revs, [before["tip"], canonical])
        self.assertEqual(self.controller.status()["head"]["ci"]["repair_outputs_revs"], revs)
        self.assertEqual(self.controller.store.journal_entries("dispatched")[-1]["detail"]["repair_outputs_revs"], revs)

    def test_output_candidates_are_bounded_and_never_repeat_or_name_the_head(self):
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        base, tip = head["base"], head["tip"]
        # Earlier versions, one of them back at the current tip and one at the base, and later
        # versions that are not previous tips at all.
        recorded = ["1" * 40, "2" * 40, tip, "2" * 40, base, "3" * 40, "4" * 40, "5" * 40]
        version = head["version"] + 1
        for offset, sha in enumerate(recorded):
            self.controller._record_tip(head["id"], version + offset, sha, self.clock())
        current = len(recorded) - 1
        head = dict(head, version=version + current, tip="6" * 40)
        self.controller._canonical = "7" * 40
        revs = self.controller._repair_outputs_revs(head)
        self.assertEqual(revs, ["4" * 40, "3" * 40, base, "2" * 40, "7" * 40])
        self.assertEqual(len(revs), len(set(revs)))
        self.assertNotIn(head["tip"], revs)
        # With the head back at its base and main there too, the base is listed once, as a previous tip.
        self.controller._canonical = base
        revs = self.controller._repair_outputs_revs(dict(head, tip="6" * 40))
        self.assertEqual(revs, ["4" * 40, "3" * 40, base, "2" * 40])

    def test_dispatch_pushes_the_staging_candidate_branch_the_feed_names(self):
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        attempt = self.controller.store.row("ci_attempts", {"batch_id": head["id"]}, order="id DESC")
        branch = f"staging-candidate-{attempt['id']}-{head['version']}"
        self.assertTrue(attempt["dispatch_id"], "the dispatch id is recorded on the reserved attempt")
        names = [name for name, _ in self.github.calls]
        pushes = [args for name, args in self.github.calls if name == "update_ref"]
        self.assertIn((f"refs/heads/{branch}", head["tip"]), pushes, "the branch carries the head")
        self.assertIn((f"refs/tauceti-queue/batches/{head['id']}/v{head['version']}", head["tip"]), pushes)
        branch_push = self.github.calls.index(("update_ref", (f"refs/heads/{branch}", head["tip"])))
        self.assertLess(branch_push, names.index("dispatch_candidate"), "the branch is pushed before the dispatch")
        self.assertEqual(self.repo.rev_parse(f"refs/heads/{branch}"), head["tip"])
        requested = feeds.observation_feed(feeds.feed_source(self.controller), PROJECT, "main", head["id"])[
            "requested_batch"
        ]
        self.assertEqual(requested["state"], "running")
        self.assertEqual(
            requested["train"],
            {
                "candidate_id": attempt["id"],
                "generation": head["version"],
                "predecessor_id": None,
                "staging_ref": branch,
            },
        )

    def test_failed_dispatch_preserves_uncertain_attempt(self):
        self.approve(101, {"A.lean": "a\n"})

        def refuse(*_args, **_kwargs):
            raise RuntimeError("dispatch refused")

        self.github.dispatch_candidate = refuse
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        attempt = self.controller.store.row("ci_attempts", {"batch_id": head["id"]})
        self.assertEqual(attempt["dispatch_state"], "uncertain")
        self.assertEqual(attempt["outcome"], "pending")
        self.assertEqual(len(attempt["request_id"]), 32)
        self.assertTrue(self.controller.store.journal_entries("dispatch-failed"))
        self.assertIn(
            "dispatch refused", self.controller.store.journal_entries("dispatch-failed")[-1]["detail"]["error"]
        )


class LostRuns(ControllerCase):
    """A run GitHub still reports queued or in progress is never lost, and is re-adopted rather than duplicated."""

    def setUp(self):
        super().setUp()
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()  # dispatch
        self.head = self.controller.store.row("batches", {"state": "head"})

    def attempt(self):
        return self.controller.store.row("ci_attempts", {"batch_id": self.head["id"]}, order="id DESC")

    def observe(self, seconds=0):
        self.clock.advance(seconds or self.controller.setting("polling_interval_seconds") + 1)
        return self.controller.tick()

    def test_default_lost_run_seconds_is_four_hours(self):
        self.assertEqual(DEFAULT_SETTINGS["lost_run_seconds"], 14400)

    def test_in_progress_run_building_for_an_hour_without_job_updates_is_not_lost(self):
        # The incident: one long `lake build` step, no phase change for an hour, GitHub says in_progress.
        self.github.start_runs()
        self.observe()
        reasons = self.observe(3601)
        attempt = self.attempt()
        self.assertEqual(attempt["outcome"], "pending", attempt["outcome_detail"])
        self.assertEqual(len(self.github.dispatches), 1, "no duplicate run is dispatched")
        self.assertFalse(any(r.startswith("stall:") for r in reasons), "under lost_run_seconds: not even a stall line")

    def test_in_progress_run_without_job_updates_is_a_stall_while_github_still_updates_the_run(self):
        self.github.start_runs()
        self.observe()
        threshold = self.controller.setting("lost_run_seconds")
        listed = self.github.read_run

        def fresh(repo, run_id, **kwargs):
            run = listed(repo, run_id, **kwargs)
            return dataclasses.replace(run, updated_at=self.clock() - 60)

        self.github.read_run = fresh
        reasons = self.observe(threshold + 1)
        self.assertEqual(self.attempt()["outcome"], "pending")
        self.assertTrue(any(r.startswith("stall:") and "not treated as lost" in r for r in reasons), reasons)
        self.assertEqual(len(self.github.dispatches), 1)

    def test_updated_at_moving_advances_last_progress(self):
        self.github.start_runs()
        self.observe()
        threshold = self.controller.setting("lost_run_seconds")
        before = self.attempt()["last_progress_at"]
        for _ in range(3):
            self.clock.advance(threshold - 100)
            self.github.runs[0].updated_at = self.clock()
            self.observe()
        attempt = self.attempt()
        self.assertEqual(attempt["outcome"], "pending", attempt["outcome_detail"])
        self.assertGreater(attempt["last_progress_at"], before + 2 * threshold)
        self.assertEqual(self.controller.status()["head"]["ci"]["updated_at"], self.github.runs[0].updated_at)

    def live_reports(self):
        """An inline background thread and a report whose counters last advanced at `advanced["at"]`."""
        from datetime import UTC, datetime

        from tauceti_queue import controller as controller_module

        class Inline:
            def __init__(self, target, **_kwargs):
                self.target = target

            def start(self):
                self.target()

        iso = lambda t: datetime.fromtimestamp(t, UTC).isoformat().replace("+00:00", "Z")  # noqa: E731
        advanced = {"at": None, "observed": None}
        reads = []

        def live(run_id, run_attempt):
            reads.append((run_id, run_attempt))
            if advanced["at"] is None:
                return None
            observed = advanced["observed"] if advanced["observed"] is not None else self.clock()
            return {"completed_tasks": 1000, "observed_at": iso(observed), "last_progress_at": iso(advanced["at"])}

        self.controller.live_progress = live
        return advanced, reads, mock.patch.object(controller_module.threading, "Thread", Inline)

    def test_advancing_live_build_counts_hold_off_the_stall_until_they_stop(self):
        # A staging build step lasts hours with no step change; its live Lake counts still move.
        advanced, reads, inline = self.live_reports()
        self.github.start_runs()
        with inline:
            self.observe()
            run = self.attempt()
            interval = self.controller.setting("stall_interval_seconds")
            for _ in range(4):
                self.clock.advance(300)
                advanced["at"] = self.clock() - 5
                self.observe(1)
                self.assertIsNone(self.controller.status()["head"]["stall"])
            self.assertGreater(self.clock() - run["last_progress_at"], interval, "the step phases alone would stall")
            self.assertEqual(reads[-1], (str(run["run_id"]), run["run_attempt"] or 1))
            # The counts stop: a stall from their last advance.
            stopped = advanced["at"]
            self.observe(interval)
            stall = self.controller.status()["head"]["stall"]
            self.assertEqual(stall["since"], stopped + interval)
            # A report that stops coming, or fails, never moves the time back.
            self.controller.live_progress = mock.Mock(side_effect=OSError("down"))
            self.observe(LIVE_PROGRESS_SECONDS)
            self.assertEqual(self.controller.status()["head"]["stall"]["since"], stopped + interval)
        self.assertEqual(self.attempt()["outcome"], "pending")

    def test_live_counts_are_read_while_github_is_unavailable_and_survive_a_restart(self):
        advanced, _reads, inline = self.live_reports()
        self.github.start_runs()
        interval = self.controller.setting("stall_interval_seconds")
        with inline:
            self.observe()
            with mock.patch.object(type(self.controller), "_fetch_canonical", side_effect=OSError("git down")):
                for _ in range(4):
                    self.clock.advance(300)
                    advanced["at"] = self.clock() - 5
                    self.observe(1)
                    self.assertIsNone(self.controller.status()["head"]["stall"])
            self.observe(1)  # persists the watermark on the reconciliation thread
            last = advanced["at"]
            restarted = reopen_controller(self.root, self.github, self.repo, self.clock)
            restarted.live_progress = mock.Mock(side_effect=OSError("ci-data down"))
            restarted.tick()
            self.assertIsNone(restarted.status()["head"]["stall"])
            self.clock.advance(last + interval - self.clock())
            self.assertEqual(restarted.status()["head"]["stall"]["since"], last + interval)

    def test_a_frozen_report_from_a_fast_clock_does_not_renew_progress(self):
        advanced, _reads, inline = self.live_reports()
        self.github.start_runs()
        interval = self.controller.setting("stall_interval_seconds")
        with inline:
            self.observe()
            start = self.clock()
            # Slightly ahead of this clock: believed, but capped once, when first seen.
            advanced.update(at=start + 120, observed=start + 120)
            self.observe(LIVE_PROGRESS_SECONDS)
            first_seen = self.clock()
            for _ in range(3):
                self.observe(LIVE_PROGRESS_SECONDS)
            self.clock.advance(first_seen + interval - self.clock())
            self.assertEqual(self.controller.status()["head"]["stall"]["since"], first_seen + interval)
            # Far ahead: not believed at all.
            advanced.update(at=self.clock() + 86400, observed=self.clock() + 86400)
            self.observe(LIVE_PROGRESS_SECONDS)
            self.assertEqual(self.controller.status()["head"]["stall"]["since"], first_seen + interval)

    def test_a_slow_read_never_blocks_the_tick_or_lands_out_of_order(self):
        self.github.start_runs()
        self.observe()
        release, started = threading.Event(), threading.Event()
        calls = []

        def slow(run_id, run_attempt):
            calls.append(run_id)
            started.set()
            release.wait(10)
            return None

        self.controller.live_progress = slow
        self.observe(LIVE_PROGRESS_SECONDS)
        self.assertTrue(started.wait(5))
        # Ticks and status go on while the read is blocked, and no second read starts.
        self.observe(LIVE_PROGRESS_SECONDS)
        self.assertIsNotNone(self.controller.status()["head"])
        self.assertEqual(len(calls), 1)
        release.set()
        for _ in range(100):
            if not self.controller._live_reading:
                break
            time.sleep(0.01)
        self.assertFalse(self.controller._live_reading)

    def test_failing_reads_are_logged_once_and_their_recovery_too(self):
        advanced, _reads, inline = self.live_reports()
        self.github.start_runs()
        advanced["at"] = self.clock()
        with inline:
            self.observe()
            outcomes = iter([RuntimeError("HTTP 403: blocked"), OSError("timed out"), None, RuntimeError("HTTP 500")])

            def failing(run_id, run_attempt):
                outcome = next(outcomes)
                if outcome is not None:
                    raise outcome
                return None

            working = self.controller.live_progress
            self.controller.live_progress = failing
            with self.assertLogs(self.controller.log, "WARNING") as logged:
                for _ in range(4):
                    self.observe(LIVE_PROGRESS_SECONDS)
            # Different errors and a missing report within one outage: still one line.
            self.assertEqual(len([m for m in logged.output if "unavailable" in m]), 1, logged.output)
            self.controller.live_progress = working
            advanced["at"] = self.clock()
            with self.assertLogs(self.controller.log, "INFO") as logged:
                self.observe(LIVE_PROGRESS_SECONDS)
            self.assertTrue(any("readable again" in m for m in logged.output))

    def test_a_failed_watermark_write_does_not_stop_polling(self):
        advanced, reads, inline = self.live_reports()
        self.github.start_runs()
        with inline:
            self.observe()
            advanced["at"] = self.clock()
            self.observe(LIVE_PROGRESS_SECONDS)
            store = self.controller.store
            with mock.patch.object(store, "set_setting", side_effect=sqlite3.OperationalError("locked")):
                self.controller._read_live_progress(self.clock() + LIVE_PROGRESS_SECONDS)
            self.assertFalse(self.controller._live_reading)
            count = len(reads)
            self.observe(LIVE_PROGRESS_SECONDS)
            self.assertGreater(len(reads), count)

    def test_live_progress_time_ignores_reports_without_counts_or_from_the_future(self):
        self.assertEqual(live_progress_at(None, 100), (None, None))
        self.assertEqual(live_progress_at({"completed_tasks": None, "observed_at": "x"}, 100), (None, None))
        bad = {"completed_tasks": 1, "observed_at": "bad", "last_progress_at": "bad"}
        self.assertEqual(live_progress_at(bad, 100), (None, None))
        report = {
            "completed_tasks": 1,
            "observed_at": "1970-01-01T00:01:40Z",
            "last_progress_at": "1970-01-01T00:03:20Z",
        }
        self.assertEqual(live_progress_at(report, 1000), ("1970-01-01T00:03:20Z", 100))
        self.assertEqual(
            live_progress_at(dict(report, observed_at="1970-01-01T00:04:00Z"), 150), ("1970-01-01T00:03:20Z", 150)
        )
        self.assertEqual(live_progress_at(report, 100 - 301 - 100), (None, None))

    def test_queued_run_is_never_lost(self):
        self.observe()
        reasons = self.observe(3 * self.controller.setting("lost_run_seconds"))
        self.assertEqual(self.attempt()["outcome"], "pending")
        self.assertTrue(any(r.startswith("stall:") and "queued" in r for r in reasons), reasons)
        self.assertEqual(len(self.github.dispatches), 1)

    def test_in_progress_run_stale_in_a_direct_read_is_lost_but_readopted_while_github_reports_it_live(self):
        self.github.start_runs()
        self.observe()
        self.observe(self.controller.setting("lost_run_seconds") + 1)
        attempt = self.attempt()
        self.assertEqual(attempt["outcome"], "infrastructure")
        self.assertTrue(attempt["outcome_detail"].startswith(LOST_IN_PROGRESS), attempt["outcome_detail"])
        self.assertIn(("read_run", (attempt["run_id"],)), self.github.calls, "the run was read directly first")
        self.observe(self.controller.setting("infrastructure_retry_backoff_seconds") + 1)
        self.assertEqual(len(self.github.dispatches), 1, "a dispatch would cancel the live run")
        self.assertEqual(self.attempt()["outcome"], "pending")
        self.assertEqual(
            self.controller.store.journal_entries("run-readopted")[-1]["detail"]["run_id"], attempt["run_id"]
        )

    def test_no_second_dispatch_for_a_tip_while_its_run_is_live(self):
        # pr-build.yml's concurrency group cancels the older staging run when a second dispatch for the
        # same candidate starts (the fake models it): the live run must survive every re-dispatch path.
        self.github.start_runs()
        self.observe()
        first = self.attempt()
        for outcome, detail in (
            ("infrastructure", "lost-run: no progress for 3600s"),
            ("infrastructure", "no-run: the dispatch produced no run"),
            ("superseded", ""),
        ):
            with self.subTest(outcome=outcome, detail=detail):
                self.controller.store.update("ci_attempts", {"id": first["id"]}, outcome=outcome, outcome_detail=detail)
                self.observe(self.controller.setting("infrastructure_retry_backoff_seconds") + 1)
                self.assertEqual(len(self.github.dispatches), 1)
                self.assertEqual(self.github.runs[0].status, "in_progress", "the live run was not cancelled")
                self.assertEqual(self.attempt()["id"], first["id"])
                self.assertEqual(self.attempt()["outcome"], "pending")
        # Once the run has really finished without a verdict, the re-dispatch goes ahead.
        self.github.runs[0].status, self.github.runs[0].conclusion = "completed", "cancelled"
        self.observe()
        self.assertEqual(self.attempt()["outcome_detail"], "run-cancelled")
        self.observe(self.controller.setting("infrastructure_retry_backoff_seconds") + 1)
        self.assertEqual(len(self.github.dispatches), 2)

    def test_retry_ci_refuses_while_a_run_for_the_tip_is_live(self):
        self.github.start_runs()
        self.observe()
        run_id = self.attempt()["run_id"]
        self.controller.store.update(
            "ci_attempts", {"id": self.attempt()["id"]}, outcome="infrastructure", outcome_detail="lost-run: old"
        )
        result = self.controller.retry_ci(PROJECT, "operator")
        self.assertEqual((result["retried"], result["reason"], result["run_id"]), (False, "live-run", run_id))
        self.assertIn("would cancel it", result["detail"])
        self.assertEqual(self.attempt()["outcome"], "infrastructure", "nothing was forgotten")
        self.github.complete_runs()
        self.assertTrue(self.controller.retry_ci(PROJECT, "operator")["retried"])

    def test_vanished_run_is_lost(self):
        self.observe()
        self.github.runs[0].vanished = True
        self.observe()
        attempt = self.attempt()
        self.assertEqual(attempt["outcome"], "infrastructure")
        self.assertEqual(attempt["outcome_detail"], f"lost-run: run {attempt['run_id']} is no longer on GitHub")

    def test_live_run_is_readopted_instead_of_redispatched(self):
        # An attempt declared lost by the old rule while its run was still building: the next
        # re-dispatch finds the run in progress and binds the attempt to it again.
        self.github.start_runs()
        self.observe()
        attempt = self.attempt()
        self.controller.store.update(
            "ci_attempts",
            {"id": attempt["id"]},
            outcome="infrastructure",
            outcome_detail="lost-run: no progress for 3600s",
        )
        reasons = self.observe(self.controller.setting("infrastructure_retry_backoff_seconds") + 1)
        self.assertEqual(len(self.github.dispatches), 1, "no duplicate run")
        readopted = self.attempt()
        self.assertEqual(readopted["id"], attempt["id"], "the same attempt, so the staging branch is unchanged")
        self.assertEqual((readopted["outcome"], readopted["run_id"]), ("pending", attempt["run_id"]))
        entry = self.controller.store.journal_entries("run-readopted")[-1]
        self.assertEqual(entry["detail"]["run_id"], attempt["run_id"])
        self.assertTrue(any("re-adopted live CI run" in r for r in reasons), reasons)
        self.github.complete_runs()
        for context in VERDICT_CONTEXTS:
            self.controller.handle_event("status", {"sha": self.head["tip"], "context": context})
        self.controller.tick()
        self.assertEqual(self.attempt()["outcome"], "pass")
        self.assertEqual(self.repo.main_sha(), self.head["tip"])

    def test_run_found_after_the_dispatch_timeout_is_readopted(self):
        self.github.runs[0].vanished = True  # GitHub lists nothing yet
        self.observe(self.controller.setting("dispatch_timeout_seconds") + 1)
        self.assertTrue(self.attempt()["outcome_detail"].startswith("no-run"))
        self.github.runs[0].vanished = False
        self.observe(self.controller.setting("infrastructure_retry_backoff_seconds") + 1)
        self.assertEqual(len(self.github.dispatches), 1)
        self.assertEqual(self.attempt()["outcome"], "pending")
        self.assertEqual(self.attempt()["run_id"], self.github.runs[0].run_id)


class SupersededRuns(ControllerCase):
    """A run left verifying a candidate the queue no longer uses is cancelled by the controller."""

    def setUp(self):
        super().setUp()
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()  # dispatch
        self.head = self.controller.store.row("batches", {"state": "head"})

    def attempts(self):
        return self.controller.store.rows("ci_attempts", {"batch_id": self.head["id"]}, order="id")

    def observe(self, seconds=0):
        self.clock.advance(seconds or self.controller.setting("polling_interval_seconds") + 1)
        return self.controller.tick()

    def replay(self):
        """Bind the first attempt to its running run, then move main so the head is replayed and dispatched again."""
        self.github.start_runs()
        self.observe()
        self.assertEqual(self.attempts()[0]["run_status"], "in_progress")
        self.repo.advance_main({"Z.lean": "z\n"})
        self.observe()
        first, second = self.attempts()
        self.assertEqual(second["batch_version"], first["batch_version"] + 1)
        return first, second

    def cancel_calls(self):
        return [args for name, args in self.github.calls if name == "cancel_run"]

    def test_dispatch_after_replay_cancels_the_previous_live_run(self):
        first, second = self.replay()
        run = self.github.runs[0]
        self.assertEqual((run.status, run.conclusion), ("completed", "cancelled"))
        self.assertEqual(self.github.runs[1].status, "queued", "the new run is left alone")
        self.assertEqual((first["outcome"], first["cancelled_by"]), ("superseded", second["id"]))
        self.assertEqual(first["cancel_result"], "cancelled")
        self.assertEqual(second["outcome"], "pending")
        entry = self.controller.store.journal_entries("ci-cancelled")[-1]["detail"]
        self.assertEqual(
            (entry["attempt_id"], entry["run_id"], entry["superseded_by"]), (first["id"], run.run_id, second["id"])
        )
        listed = self.controller.status()["head"]["cancelled_runs"]
        self.assertEqual(
            [(c["attempt_id"], c["run_id"], c["superseded_by"]) for c in listed],
            [(first["id"], run.run_id, second["id"])],
        )
        self.assertEqual(self.controller.status()["head"]["ci"]["attempt_id"], second["id"])

    def test_no_cancel_when_the_previous_run_has_completed(self):
        self.github.start_runs()
        self.observe()
        run = self.github.runs[0]
        run.status, run.conclusion, run.completed_at = "completed", "cancelled", self.clock()
        self.observe()
        self.assertEqual(self.attempts()[0]["run_status"], "completed")
        self.repo.advance_main({"Z.lean": "z\n"})
        self.observe()
        self.assertEqual(len(self.attempts()), 2)
        self.assertEqual(self.cancel_calls(), [])
        self.assertEqual(self.controller.store.journal_entries("ci-cancelled"), [])
        self.assertIsNone(self.attempts()[0]["cancelled_at"])
        self.assertEqual(self.controller.status()["head"]["cancelled_runs"], [])

    def test_rebase_conflict_cancels_obsolete_ci_before_a_replacement_can_dispatch(self):
        self.github.start_runs()
        self.observe()
        self.repo.advance_main({"A.lean": "conflicting main version\n"})
        self.observe()
        task = self.controller.store.row("tasks", {"batch_id": self.head["id"], "state": "open"})
        self.assertEqual(task["kind"], "rebase_conflict")
        self.assertEqual(len(self.github.dispatches), 1)
        self.assertEqual(self.github.runs[0].conclusion, "cancelled")
        self.assertEqual(self.attempts()[0]["outcome"], "superseded")
        self.assertEqual(self.attempts()[0]["cancel_reason"], "canonical advanced; rebase incomplete")
        self.observe()
        self.assertEqual(len(self.cancel_calls()), 1)

    def test_canonical_advance_cancels_ci_but_preserves_the_active_repair_claim(self):
        self.github.start_runs()
        self.observe()
        self.controller._create_task(self.head, "repair", self.head["base"], [], self.clock())
        task = self.controller.claim_task("worker", "admin-worker")
        self.assertIsNotNone(task)
        self.repo.advance_main({"Z.lean": "z\n"})
        self.observe()
        self.assertEqual(self.github.runs[0].conclusion, "cancelled")
        self.assertEqual(len(self.github.dispatches), 1)
        self.assertEqual(self.controller.store.row("tasks", {"id": task.task_id})["state"], "open")
        self.assertEqual(self.controller._active_claims(self.head["id"])[0]["task_id"], task.task_id)
        self.assertEqual(self.attempts()[0]["cancel_reason"], "canonical advanced; rebase waits for worker")

    def test_a_failed_cancel_never_blocks_the_dispatch_and_is_retried_until_settled(self):
        self.github.fail_next["cancel_run"] = 3
        first, second = self.replay()
        self.assertEqual(len(self.github.dispatches), 2, "the new attempt was dispatched")
        self.assertEqual(second["dispatch_id"], "dispatch-2")
        self.assertEqual(first["outcome"], "superseded")
        self.assertTrue(first["cancel_result"].startswith("failed:"), first["cancel_result"])
        intent = self.controller._cancel_intents()[first["id"]]
        self.assertEqual(intent["tries"], 1)
        self.assertGreater(intent["retry_at"], self.clock())
        for _ in range(4):
            self.observe(self.controller.setting("outbox_retry_max_seconds") + 1)
        self.assertEqual(len(self.cancel_calls()), 4, "one inline call, two failed retries and the one that settles")
        self.assertEqual(self.github.runs[0].conclusion, "cancelled")
        self.assertEqual(self.attempts()[0]["cancel_result"], "cancelled")
        self.assertEqual(self.controller._cancel_intents(), {})
        self.assertIsNone(self.controller.store.row("outbox", {"kind": "cancel_run"}))
        self.assertEqual(self.attempts()[1]["outcome"], "pending")

    def test_a_failed_cancel_backs_off_before_its_retry(self):
        self.github.fail_next["cancel_run"] = 1
        self.replay()
        self.controller._settle_cancel_intents(self.clock())
        self.assertEqual(len(self.cancel_calls()), 1, "the retry waits out its backoff")
        self.observe()
        self.assertEqual(len(self.cancel_calls()), 2)
        self.assertEqual(self.github.runs[0].conclusion, "cancelled")
        self.assertEqual(self.attempts()[0]["cancel_result"], "cancelled")
        self.assertEqual(self.controller._cancel_intents(), {})

    def test_a_queued_outbox_cancel_that_fails_hands_over_to_a_cancel_intent(self):
        # An entry enqueued by an earlier controller, which retried a failed cancel once through the outbox.
        self.github.cancel_run = None
        first, _second = self.replay()
        del self.github.cancel_run
        self.github.fail_next["cancel_run"] = 1
        payload = {"run_id": first["run_id"], "attempt_id": first["id"]}
        self.assertTrue(self.controller._perform("cancel_run", payload, self.clock()).startswith("cancel-intent:"))
        self.assertIn(first["id"], self.controller._cancel_intents())
        self.observe()
        self.assertEqual(self.github.runs[0].conclusion, "cancelled")
        self.assertEqual(self.controller._cancel_intents(), {})

    def test_a_landed_batch_cancels_a_straggler(self):
        # A controller unable to cancel at dispatch (as before this was added) leaves the old run going.
        self.github.cancel_run = None
        first, second = self.replay()
        del self.github.cancel_run
        self.assertEqual(self.github.runs[0].status, "in_progress")
        self.assertIsNone(first["cancelled_at"])
        head = self.controller.store.row("batches", {"id": self.head["id"]})
        self.github.runs[0].verdict = "lost"  # `complete_runs` leaves it running
        self.github.complete_runs()
        for context in VERDICT_CONTEXTS:
            self.controller.handle_event("status", {"sha": head["tip"], "context": context})
        self.controller.tick()
        self.assertEqual(self.controller.store.row("batches", {"id": head["id"]})["state"], "landed")
        straggler = self.attempts()[0]
        self.assertEqual(self.github.runs[0].conclusion, "cancelled")
        self.assertEqual((straggler["cancel_reason"], straggler["cancelled_by"]), ("batch landed", None))
        self.assertEqual(self.attempts()[1]["outcome"], "pass")

    def test_rebuilding_the_head_cancels_its_live_run(self):
        self.github.start_runs()
        self.observe()
        result = self.controller.rebuild_head(PROJECT, "kim-em")
        self.assertTrue(result["rebuilt"], result)
        self.assertEqual(self.github.runs[0].conclusion, "cancelled")
        self.assertEqual(self.attempts()[0]["cancel_reason"], f"head rebuilt as version {result['version']}")

    def test_the_lost_run_detector_ignores_a_superseded_attempt(self):
        # GitHub accepts the cancel but the run lingers in progress, silent.
        lingering = []
        self.github.cancel_run = lambda repo, run_id: lingering.append(run_id) or "cancelled"
        first, second = self.replay()
        self.assertEqual(lingering, [first["run_id"]])
        self.assertEqual(self.github.runs[0].status, "in_progress")
        self.github.start_runs()
        self.observe()
        self.observe(self.controller.setting("lost_run_seconds") + 1)
        first, second = self.attempts()
        self.assertEqual(first["outcome"], "superseded")
        verdicts = [e["detail"]["attempt_id"] for e in self.controller.store.journal_entries("ci-infrastructure")]
        self.assertNotIn(first["id"], verdicts)
        self.assertEqual(self.controller.status()["head"]["cancelled_runs"][0]["attempt_id"], first["id"])
        # Nor is it re-adopted as the live run for the tip it built.
        head = self.controller.store.row("batches", {"id": self.head["id"]})
        self.assertIsNone(self.controller._live_run(dict(head, tip=first["head_sha"], base=first["base_sha"]), [first]))


class Rebuild(ControllerCase):
    def test_rebuild_head_regenerates_the_chain_supersedes_the_task_and_redispatches(self):
        head = self.failing_head()
        task = self.controller.store.row("tasks", {"batch_id": head["id"], "state": "open"})
        self.assertIsNotNone(task)
        result = self.controller.rebuild_head(PROJECT, "kim-em")
        self.assertTrue(result["rebuilt"], result)
        self.assertEqual(result["version"], head["version"] + 1)
        self.assertEqual(result["tasks_superseded"], 1)
        rebuilt = self.controller.store.row("batches", {"id": head["id"]})
        self.assertEqual((rebuilt["version"], rebuilt["tip"]), (head["version"] + 1, result["tip"]))
        self.assertEqual(self.controller.store.row("tasks", {"id": task["id"]})["state"], "superseded")
        dispatches = len(self.github.dispatches)
        self.controller.tick()
        self.assertEqual(len(self.github.dispatches), dispatches + 1, "the rebuilt head is dispatched again")
        self.assertEqual(
            self.repo.rev_parse(f"refs/tauceti-queue/batches/{head['id']}/v{rebuilt['version']}"), result["tip"]
        )
        attempt = self.controller.store.row("ci_attempts", {"batch_id": head["id"]}, order="id DESC")
        self.assertEqual((attempt["batch_version"], attempt["head_sha"]), (rebuilt["version"], rebuilt["tip"]))

    def test_rebuild_head_is_refused_without_a_head(self):
        self.assertEqual(self.controller.rebuild_head(PROJECT, "kim-em"), {"rebuilt": False, "reason": "no-head"})


class PreRebase(ControllerCase):
    """The next open batch is replayed onto the head only once the head's chain is submitted."""

    def setUp(self):
        super().setUp()
        self.controller.set_setting("repair_concurrency", 2, "kim")  # room for one background claim

    def open_batch(self):
        return self.controller.store.row("batches", {"state": "open"})

    def pre_rebased(self):
        return self.controller.store.journal_entries("pre-rebased")

    def test_never_before_the_heads_chain_is_submitted(self):
        blocked = self.controller._pre_rebase_blocked
        self.assertEqual(blocked(None), "no head")
        # Unpublished: the head is sealed but never dispatched, so it is not waiting for a verdict.
        self.controller.set_setting("publication_enabled", False, "kim")
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        self.approve(102, {"B.lean": "b\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        self.assertEqual(blocked(head), f"head {head['id']} v{head['version']} is not dispatched")
        self.assertEqual((self.open_batch()["pre_rebase_state"], self.pre_rebased()), ("", []))
        self.assertIsNone(self.controller.status()["open_batches"][0]["pre_rebase"])
        # Dispatched and waiting for CI: now it is replayed.
        self.controller.set_setting("publication_enabled", True, "kim")
        self.controller.tick()
        self.assertIsNone(blocked(head))
        self.assertEqual([e["detail"]["onto"] for e in self.pre_rebased()], [head["tip"]])
        # Main moves past the head's base: the head must be rebased (and its CI rerun) first.
        self.repo.advance_main({"Z.lean": "z\n"})
        self.controller._observe_canonical(self.controller._fetch_canonical(), self.clock())
        self.assertEqual(blocked(head), f"head {head['id']} is not yet based on main")

    def test_never_while_the_head_has_an_open_task(self):
        head = self.failing_head()
        self.approve(102, {"B.lean": "b\n"})
        self.controller.tick()
        self.assertEqual(self.controller._pre_rebase_blocked(head), f"head {head['id']} has an open task")
        self.assertEqual(self.open_batch()["pre_rebase_state"], "")
        self.assertEqual(self.pre_rebased(), [])
        self.assertEqual(self.controller.claim_task("w", "admin-worker").kind, "repair")

    def test_rebuilding_the_head_discards_the_pre_rebase_and_it_is_redone(self):
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        self.approve(102, {"B.lean": "b\n"})
        self.controller.tick()
        self.assertEqual(self.open_batch()["pre_rebase_state"], "clean")
        self.assertTrue(self.controller.rebuild_head(PROJECT, "kim")["rebuilt"])
        batch = self.open_batch()
        self.assertEqual((batch["pre_rebase_state"], batch["pre_rebase_tip"]), ("", None))
        self.assertEqual(
            self.controller.store.journal_entries("pre-rebase-discarded")[0]["detail"]["reason"], "head-rebuilt"
        )
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        self.assertEqual(self.open_batch()["pre_rebase_onto"], head["tip"])
        self.assertEqual(len(self.pre_rebased()), 2)

    def conflicting_batch(self):
        """A head waiting on CI and an open batch whose member 102 conflicts with it on `Shared.lean`."""
        self.approve(101, {"Shared.lean": "line one\nline two by 101\nline three\n"})
        self.controller.tick()
        self.approve(102, {"Shared.lean": "line one\nline two by 102\nline three\n"})
        return self.controller.tick()

    def open_tasks(self, batch):
        return self.controller.store.rows("tasks", {"batch_id": batch["id"], "state": "open"}, order="id")

    def test_successor_rebases_directly_without_old_base_preparation(self):
        self.controller.set_setting("prepare_min_members", 1, "kim")
        self.controller.set_setting("prepare_quiet_seconds", 0, "kim")
        self.conflicting_batch()
        batch = self.open_batch()
        self.assertEqual([t["kind"] for t in self.open_tasks(batch)], ["pre_rebase"])
        self.assertEqual(self.controller.claim_task("w", "admin-worker").kind, "pre_rebase")
        self.assertIsNone(batch["prepared_version"])

    def test_the_next_heads_pre_rebase_takes_the_newest_later_preparations_slot(self):
        """Background slots full of later batches' preparations: the next head's pre-rebase takes the
        newest one's slot, and the slot kept for head work stays free."""
        for name, value in (
            ("repair_concurrency", 3),
            ("background_start_limit", 3),
            ("open_batch_limit", 3),
            ("prepare_open_batches", False),
        ):
            self.controller.set_setting(name, value, "kim")
        self.controller.set_setting("publication_enabled", False, "kim")  # holds the pre-rebase off
        self.approve(101, {"Shared.lean": "line one\nline two by 101\nline three\n"})
        self.controller.tick()
        for number in (102, 103, 104):  # each conflicts with the open batches before it
            self.approve(number, {"Shared.lean": f"line one\nline two by {number}\nline three\n"})
            self.controller.tick()
        successor, later, last = self.controller.store.rows("batches", {"state": "open"}, order="id")
        for batch in (later, last):
            self.controller._create_task(batch, "prepare", batch["base"], [], self.clock())
        first = self.controller.claim_task("w1", "admin-worker")
        self.clock.advance(1)
        second = self.controller.claim_task("w2", "admin-worker")
        self.assertEqual(
            {(first.kind, first.batch_id), (second.kind, second.batch_id)},
            {("prepare", later["id"]), ("prepare", last["id"])},
        )
        self.controller.set_setting("publication_enabled", True, "kim")
        self.controller.tick()
        [pre_rebase] = [t for t in self.open_tasks(successor) if t["kind"] == "pre_rebase"]
        third = self.controller.claim_task("w3", "admin-worker")
        self.assertEqual((third.kind, third.task_id), ("pre_rebase", pre_rebase["id"]))
        released = self.controller.store.row("tasks", {"id": second.task_id})
        self.assertEqual((released["state"], released["resolution"]), ("superseded", "pre-rebase-first"))
        self.assertEqual(
            self.controller.store.row("tasks", {"id": first.task_id})["state"], "open", "the older one keeps its slot"
        )
        self.assertEqual(len(self.controller._active_task_claims()), 2, "the claims did not grow")
        self.assertIsNone(self.controller.claim_task("w4", "admin-worker"), "the slot kept for head work stays free")
        self.assertEqual(len(self.controller.store.journal_entries("pre-rebase-first")), 1)

    def test_claims_carry_the_lean_job_budget_settings(self):
        self.conflicting_batch()
        self.assertEqual((DEFAULT_SETTINGS["critical_lean_jobs"], DEFAULT_SETTINGS["repair_lean_job_budget"]), (32, 48))
        task = self.controller.claim_task("w", "admin-worker")
        self.assertEqual(task.extra["lean_budget"], {"critical_jobs": 32, "host_jobs": 48})
        self.controller.set_setting("critical_lean_jobs", 0, "kim")
        self.assertEqual(self.controller.lean_budget(), {"critical_jobs": 0, "host_jobs": 48}, "renewals carry it")
        with self.assertRaises(ControllerError):
            self.controller.set_setting("repair_lean_job_budget", -1, "kim")

    def test_prepare_claims_carry_the_whole_library_checks_setting(self):
        """Decision 395 C: a prepare leaves the audit's import and axiom scan to CI unless the setting is on;
        only a prepare's claim carries it."""
        self.assertIs(DEFAULT_SETTINGS["prepare_whole_library_checks"], False)
        self.controller.set_setting("prepare_min_members", 1, "kim")
        self.controller.set_setting("prepare_quiet_seconds", 0, "kim")
        self.controller.set_setting("pre_rebase_enabled", False, "kim")
        self.conflicting_batch()
        task = self.controller.claim_task("w", "admin-worker")
        self.assertEqual(task.kind, "prepare")
        self.assertIs(task.extra["whole_library_checks"], False)
        self.controller.release_task(task.task_id, task.claim_token, "worker-stopped", "")
        self.controller.set_setting("prepare_whole_library_checks", True, "kim")
        again = self.controller.claim_task("w", "admin-worker")
        self.assertEqual(again.kind, "prepare")
        self.assertIs(again.extra["whole_library_checks"], True)

    def test_prepare_claims_carry_the_module_time_limits(self):
        """Decision 395 B: the per-module elaboration limit's runtime settings reach a prepare's worker."""
        self.controller.set_setting("prepare_min_members", 1, "kim")
        self.controller.set_setting("prepare_quiet_seconds", 0, "kim")
        self.controller.set_setting("pre_rebase_enabled", False, "kim")
        self.conflicting_batch()
        task = self.controller.claim_task("w", "admin-worker")
        self.assertEqual(task.kind, "prepare")
        self.assertEqual(
            task.extra["module_time_limits"],
            {"new_seconds": 300, "slowdown_percent": 150, "slowdown_seconds": 60, "queue_factor_percent": 150},
        )
        self.controller.release_task(task.task_id, task.claim_token, "worker-stopped", "")
        self.controller.set_setting("module_time_new_limit_seconds", 0, "kim")
        again = self.controller.claim_task("w", "admin-worker")
        self.assertEqual(again.extra["module_time_limits"]["new_seconds"], 0)

    def test_background_checks_yield_when_the_predecessor_lands(self):
        self.conflicting_batch()
        task = self.controller.claim_task("w", "admin-worker")
        self.assertEqual(task.kind, "pre_rebase")
        self.assertEqual(task.extra["renew_after"], 15)
        self.github.complete_runs()
        for context in VERDICT_CONTEXTS:
            self.controller.handle_event("status", {"sha": self.github.runs[-1].head_sha, "context": context})
        self.controller.tick()
        self.assertIsNone(self.controller._head(), "the source claim still owns the successor")
        self.controller.renew_task(task.task_id, task.claim_token)

    def test_a_pre_rebase_in_flight_when_the_head_lands_is_what_the_next_head_seals_with(self):
        """Its work is not lost: promotion waits for the claim, and the submitted chain, already on the
        landed head's tip (now `main`), becomes the head without another rebase."""
        self.conflicting_batch()
        batch = self.open_batch()
        resolved = "line one\nline two by 101 and 102\nline three\n"
        agent = ScriptedAgent(
            "w",
            "admin-worker",
            self.repo,
            self.root / "agent",
            lambda task: {f"{PROJECT}#102": Resolution({"Shared.lean": resolved}, explanation="Kept both edits.")},
        )
        task = agent.claim(self.controller)
        self.assertEqual(task.kind, "pre_rebase")
        self.land_head()
        self.assertIsNone(self.controller._head(), "promotion waits for the pre-rebase")
        tip = agent.produce(task)
        self.assertTrue(self.controller.submit_task(task.task_id, task.claim_token, tip).accepted)
        self.controller.tick()
        head = self.controller._head()
        self.assertEqual((head["id"], head["base"]), (batch["id"], self.repo.main_sha()))
        self.assertEqual(self.repo.file_at(head["tip"], "Shared.lean"), resolved)
        self.assertEqual(
            self.controller.store.rows("tasks", {"batch_id": batch["id"], "kind": "rebase_conflict"}),
            [],
            "no new rebase",
        )

    def assert_pre_rebase_kept_past_the_landed_tip(self, land):
        """`main` is past the head's tip when the next head seals: the claimed task, made on that tip, is
        preserved rather than superseded, and its result is carried onto `main`."""
        self.conflicting_batch()
        batch = self.open_batch()
        resolved = "line one\nline two by 101 and 102\nline three\n"
        agent = ScriptedAgent(
            "w",
            "admin-worker",
            self.repo,
            self.root / "agent",
            lambda task: {f"{PROJECT}#102": Resolution({"Shared.lean": resolved}, explanation="Kept both edits.")},
        )
        task = agent.claim(self.controller)
        self.assertEqual(task.kind, "pre_rebase")
        land(self.controller._head())
        self.assertIsNone(self.controller._head(), "promotion waits for the pre-rebase")
        self.assertEqual(self.controller.store.row("tasks", {"id": task.task_id})["state"], "open")
        self.assertEqual(
            [e["detail"] for e in self.controller.store.journal_entries("landing-preserved")],
            [{"tasks": [task.task_id]}],
        )
        tip = agent.produce(task)
        self.assertTrue(self.controller.submit_task(task.task_id, task.claim_token, tip).accepted)
        self.controller.tick()
        head = self.controller._head()
        self.assertEqual((head["id"], head["base"]), (batch["id"], self.repo.main_sha()))
        self.assertEqual(self.repo.file_at(head["tip"], "Shared.lean"), resolved)
        self.assertEqual(self.repo.file_at(head["tip"], "Other.lean"), "other\n")
        self.assertEqual(self.controller.store.count("tasks", {"kind": "rebase_conflict"}), 0)

    def test_a_pre_rebase_in_flight_is_kept_when_main_moves_on_after_the_landing(self):
        def land(head):
            self.github.complete_runs()
            for context in VERDICT_CONTEXTS:
                self.controller.handle_event("status", {"sha": self.github.runs[-1].head_sha, "context": context})
            self.controller.tick()  # promotes the head and records the landing
            self.repo.advance_main({"Other.lean": "other\n"})
            self.controller.tick()

        self.assert_pre_rebase_kept_past_the_landed_tip(land)

    def claimed_pre_rebase_adding_extra(self):
        """The conflicting batch's pre-rebase, claimed, whose resolution of 102 also adds `Extra.lean`."""
        self.conflicting_batch()
        resolved = "line one\nline two by 101 and 102\nline three\n"
        agent = ScriptedAgent(
            "w",
            "admin-worker",
            self.repo,
            self.root / "agent",
            lambda task: {
                f"{PROJECT}#102": Resolution(
                    {"Shared.lean": resolved, "Extra.lean": "from the pre-rebase\n"}, explanation="Kept both edits."
                )
            },
        )
        task = agent.claim(self.controller)
        self.assertEqual(task.kind, "pre_rebase")
        return agent, task

    def assert_pre_rebase_unused(self, batch, reason, source_pr):
        """The head's own chain was replayed onto `main`, and the journal says why its pre-rebase was not used."""
        head = self.controller._head()
        self.assertEqual(head["id"], batch["id"])
        self.assertEqual(
            [t["kind"] for t in self.controller.store.rows("tasks", {"batch_id": batch["id"], "state": "open"})],
            ["rebase_conflict"],
        )
        [entry] = self.controller.store.journal_entries("pre-rebase-unused", batch["id"])
        detail = entry["detail"]
        self.assertEqual((detail["reason"], detail["source_pr"], detail["paths"]), (reason, source_pr, ["Extra.lean"]))
        self.assertEqual(detail["onto"], self.repo.main_sha())
        # The head-time task starts from the pre-rebased chain: the worker reuses its resolutions and
        # resolves only what is left (`repair_task.seed_pre_rebased`).
        [task] = self.controller.store.rows("tasks", {"batch_id": batch["id"], "state": "open"})
        [pre_rebased] = [d for d in loads(task["diagnostics"]) if d.get("kind") == "pre_rebased_chain"]
        self.assertEqual(
            pre_rebased,
            {
                "kind": "pre_rebased_chain",
                "base": detail["pre_rebase_onto"],
                "tip": detail["pre_rebase_tip"],
                "source": detail["pre_rebase_source"],
            },
        )
        ref = self.controller.pre_rebased_ref(batch["id"], pre_rebased["tip"])
        self.assertEqual(chain.resolve_commit(self.controller.clone, ref), pre_rebased["tip"])
        claimed = self.controller.claim_task("head-worker", "admin-worker")
        self.assertEqual((claimed.task_id, claimed.kind), (task["id"], "rebase_conflict"))
        self.assertIn(ref, claimed.retained_refs)
        # A ref retained while publication was off reaches GitHub with the live batches' refs.
        key = f"retain:{ref}:{pre_rebased['tip']}"
        self.controller.store.execute("DELETE FROM outbox WHERE key=?", (key,))
        self.controller._republish_retained_refs(self.clock())
        self.assertIsNotNone(self.controller.store.row("outbox", {"key": key}))
        # A later pass that declines again for the same head version, `main` and reason adds nothing.
        self.assertFalse(self.controller._seal_from_pre_rebase(head, self.repo.main_sha(), self.clock()))
        self.assertEqual(len(self.controller.store.journal_entries("pre-rebase-unused")), 1, "journaled once")
        self.assertEqual(self.controller.status()["counters"]["pre_rebases_unused"], 1)

    def test_a_pre_rebase_whose_extension_conflicts_at_the_seal_is_journaled_as_unused(self):
        """Batch 484: a member inserted while the pre-rebase was claimed replays onto the open batch's own
        chain but not onto the adopted pre-rebase, so the seal replays the whole chain onto `main`."""
        agent, task = self.claimed_pre_rebase_adding_extra()
        batch = self.open_batch()
        self.approve(103, {"Extra.lean": "from 103\n"})
        self.controller.tick()
        self.assertEqual([m["number"] for m in self.controller.members(batch["id"])], [102, 103])
        self.land_head()
        self.assertIsNone(self.controller._head(), "promotion waits for the pre-rebase")
        tip = agent.produce(task)
        self.assertTrue(self.controller.submit_task(task.task_id, task.claim_token, tip).accepted)
        self.controller.tick()
        self.assert_pre_rebase_unused(batch, "extension-conflict", f"{PROJECT}#103")

    def test_a_pre_rebase_whose_carry_conflicts_at_the_seal_is_journaled_as_unused(self):
        """Batch 479: `main` moved past the tip the pre-rebase was made on, and it does not replay onto
        `main`."""
        agent, task = self.claimed_pre_rebase_adding_extra()
        batch = self.open_batch()
        self.github.complete_runs()
        for context in VERDICT_CONTEXTS:
            self.controller.handle_event("status", {"sha": self.github.runs[-1].head_sha, "context": context})
        self.controller.tick()  # promotes the head and records the landing
        self.repo.advance_main({"Extra.lean": "from main\n"})
        self.controller.tick()
        self.assertIsNone(self.controller._head(), "promotion waits for the pre-rebase")
        tip = agent.produce(task)
        self.assertTrue(self.controller.submit_task(task.task_id, task.claim_token, tip).accepted)
        self.controller.tick()
        self.assert_pre_rebase_unused(batch, "carry-conflict", f"{PROJECT}#102")

    def test_a_pre_rebase_in_flight_is_kept_when_the_landing_is_observed_past_the_tip(self):
        def land(head):
            # The head lands outside the controller, with a commit on top of it.
            self.repo.commit_branch(
                {"Other.lean": "other\n"}, "admin change", start=head["tip"], push_to="refs/heads/main"
            )
            self.assertEqual(self.controller.store.journal_entries("landing-preserved"), [])
            self.controller.tick()

        self.assert_pre_rebase_kept_past_the_landed_tip(land)

    def batch_conflicting_in_the_middle(self):
        """A head waiting on CI and an open batch [103, 102, 104] whose member 102 conflicts with it."""
        self.approve(101, {"Shared.lean": "line one\nline two by 101\nline three\n"})
        self.controller.tick()
        for number, files in (
            (103, {"B.lean": "b\n"}),
            (102, {"Shared.lean": "line one\nline two by 102\nline three\n"}),
            (104, {"C.lean": "c\n"}),
        ):
            self.approve(number, files)
            self.controller.tick()
        batch = self.open_batch()
        self.assertEqual([m["number"] for m in self.controller.members(batch["id"])], [103, 102, 104])
        self.assertEqual(batch["pre_rebase_state"], "conflict")
        return batch

    def land_head(self):
        self.github.complete_runs()
        for context in VERDICT_CONTEXTS:
            self.controller.handle_event("status", {"sha": self.github.runs[-1].head_sha, "context": context})
        self.controller.tick()  # promotes the head
        self.controller.tick()  # observes the landing and seals

    def assert_clean_prefix_sealed(self, batch):
        head = self.controller._head()
        self.assertGreater(head["id"], batch["id"])
        self.assertEqual([m["number"] for m in self.controller.members(head["id"])], [103])
        self.assertEqual(head["base"], self.repo.main_sha())
        self.assertEqual(self.repo.file_at(head["tip"], "B.lean"), "b\n")
        self.assertEqual(len(self.github.runs), 2, "the clean prefix is dispatched in the same pass")
        self.assertEqual(self.controller.input_for(PROJECT, 103)["batch_id"], head["id"])
        # The rest stays in the batch, still first in line, on the moved member's own commit.
        left = self.controller._open_batch()
        self.assertEqual(left["id"], batch["id"])
        self.assertEqual((left["tip"], left["version"]), (batch["tip"], batch["version"] + 1))
        self.assertEqual(
            [(m["number"], m["position"]) for m in self.controller.members(left["id"])], [(102, 0), (104, 1)]
        )
        self.assertEqual(len(chain.chain_commits(self.repo.clone, left["base"], left["tip"])), 2)
        for number in (102, 104):
            row = self.controller.input_for(PROJECT, number)
            self.assertEqual((row["state"], row["batch_id"]), ("inserted", batch["id"]))
            self.assertEqual(self.github.comments_for(number), [])
        [entry] = self.controller.store.journal_entries("clean-prefix-sealed")
        self.assertEqual(
            (entry["detail"]["kept"], entry["detail"]["left"], entry["detail"]["conflict"]),
            ([103], [102, 104], f"{PROJECT}#102"),
        )
        self.assertEqual(self.controller.store.count("tasks", {"kind": "rebase_conflict"}), 0)
        # Once the new head is dispatched the batch is replayed onto it and conflicts again.
        self.controller.tick()
        task = self.controller.store.row("tasks", {"batch_id": batch["id"], "state": "open", "kind": "pre_rebase"})
        self.assertEqual((task["onto"], task["base"]), (head["tip"], left["base"]))
        return head

    def test_a_claimed_pre_rebase_conflict_is_kept_when_the_head_lands(self):
        """The claimed task was made on the tip that landed: the seal waits for it rather than splitting
        off the clean prefix, and the whole batch becomes the head from its resolution."""
        batch = self.batch_conflicting_in_the_middle()
        resolved = "line one\nline two by 101 and 102\nline three\n"
        agent = ScriptedAgent(
            "w",
            "admin-worker",
            self.repo,
            self.root / "agent",
            lambda task: {f"{PROJECT}#102": Resolution({"Shared.lean": resolved}, explanation="Kept both edits.")},
        )
        task = agent.claim(self.controller)
        self.assertEqual(task.kind, "pre_rebase")
        self.land_head()
        self.assertIsNone(self.controller._head(), "promotion waits for the pre-rebase")
        self.assertEqual(self.controller.store.journal_entries("clean-prefix-sealed"), [])
        self.assertEqual(self.controller.store.row("tasks", {"id": task.task_id})["state"], "open")
        tip = agent.produce(task)
        self.assertTrue(self.controller.submit_task(task.task_id, task.claim_token, tip).accepted)
        self.controller.tick()
        head = self.controller._head()
        self.assertEqual((head["id"], head["base"]), (batch["id"], self.repo.main_sha()))
        self.assertEqual([m["number"] for m in self.controller.members(head["id"])], [103, 102, 104])
        self.assertEqual(self.repo.file_at(head["tip"], "Shared.lean"), resolved)
        self.assertEqual(self.controller.store.count("tasks", {"kind": "rebase_conflict"}), 0)

    def test_a_released_pre_rebase_conflict_seals_the_clean_prefix(self):
        batch = self.batch_conflicting_in_the_middle()
        task = self.controller.claim_task("w", "admin-worker")
        self.assertEqual(task.kind, "pre_rebase")
        self.land_head()
        self.assertIsNone(self.controller._head(), "promotion waits for the claim")
        self.controller.release_task(task.task_id, task.claim_token, "worker-stopped")
        self.controller.tick()
        self.assert_clean_prefix_sealed(batch)
        row = self.controller.store.row("tasks", {"id": task.task_id})
        self.assertEqual((row["state"], row["resolution"]), ("superseded", "clean-prefix"))

    def test_an_unclaimed_pre_rebase_conflict_seals_the_clean_prefix_too(self):
        batch = self.batch_conflicting_in_the_middle()
        self.land_head()
        head = self.assert_clean_prefix_sealed(batch)
        # The prefix lands; the batch then seals and its conflict is a `rebase_conflict` task.
        self.land_head()
        self.assertEqual(self.repo.file_at("main", "B.lean"), "b\n")
        self.assertEqual(self.controller.store.row("batches", {"id": head["id"]})["state"], "landed")
        self.assertEqual(self.controller._head()["id"], batch["id"])
        self.assertEqual(self.controller.store.count("tasks", {"kind": "rebase_conflict"}), 1)

    def test_verified_pre_rebase_needs_no_second_preparation(self):
        ref = "a" * 40
        pin = f'[tools.tools]\nrepo = "org/Tools"\nref = "{ref}"\n'
        self.repo.advance_main({"tauceti.toml": pin})
        self.controller.set_setting("prepare_min_members", 1, "kim")
        self.controller.set_setting("prepare_quiet_seconds", 0, "kim")
        self.conflicting_batch()
        agent = ScriptedAgent(
            "w",
            "admin-worker",
            self.repo,
            self.root / "agent",
            lambda task: {
                f"{PROJECT}#102": Resolution({"Shared.lean": "combined\n"}, explanation="Resolved both changes.")
            },
        )
        task = agent.claim(self.controller)
        tip = agent.produce(task)
        evidence = {"tip": tip, "base": task.onto, "tools": f"org/Tools@{ref}", "scope": "build"}
        row = self.controller.store.row("tasks", {"id": task.task_id})
        for stale in ({"tip": task.tip}, {"base": task.base}, {"tools": "org/Tools@" + "b" * 40}):
            notes = json.dumps({"pre_rebase_verification": dict(evidence, **stale)})
            self.assertFalse(self.controller._verified_pre_rebase(row, tip, notes))
        result = self.controller.submit_task(
            task.task_id, task.claim_token, tip, json.dumps({"pre_rebase_verification": evidence})
        )
        self.assertTrue(result.accepted, result)
        # On a head tip that passed its own verification (decision 174), the mark stands.
        head = self.controller._head()
        self.controller.store.update("batches", {"id": head["id"]}, verified_tip=head["tip"])
        self.controller.tick()
        self.assertEqual(self.open_batch()["pre_rebase_prepared"], tip)
        self.assertEqual(self.open_tasks(self.open_batch()), [])

    def test_a_pre_rebase_saves_no_repair_checkpoint(self):
        """Decision 153 (S1): a `pre_rebase` task resolves conflicts only, so it has no repair to checkpoint;
        the next claim gets the task as it was, and the resolved chain is adopted as usual."""
        self.conflicting_batch()
        agent = ScriptedAgent(
            "w",
            "admin-worker",
            self.repo,
            self.root / "agent",
            lambda task: {
                f"{PROJECT}#102": Resolution({"Shared.lean": "combined\n"}, explanation="Resolved both changes.")
            },
        )
        task = agent.claim(self.controller)
        self.assertNotIn("can_checkpoint_repair", task.extra)
        tip = agent.produce(task)
        notes = json.dumps({"repair_checkpoint": [{"kind": "lint", "module": "Shared", "message": "unused"}]})
        result = self.controller.submit_task(task.task_id, task.claim_token, tip, notes, checkpoint=True)
        self.assertEqual((result.accepted, result.reason), (False, "invalid-repair-checkpoint"))
        adoption = self.controller.submit_task(task.task_id, task.claim_token, tip)
        self.assertTrue(adoption.accepted, adoption)
        self.assertEqual(self.open_batch()["pre_rebase_tip"], tip)

    def test_claimed_own_base_preparation_finishes_before_rebase(self):
        self.controller.set_setting("prepare_min_members", 1, "kim")
        self.controller.set_setting("prepare_quiet_seconds", 0, "kim")
        self.controller.set_setting("pre_rebase_enabled", False, "kim")
        self.conflicting_batch()
        batch = self.open_batch()
        self.assertEqual([t["kind"] for t in self.open_tasks(batch)], ["prepare"], "one background kind per batch")
        task = self.controller.claim_task("w", "admin-worker")
        self.assertEqual(task.kind, "prepare")
        self.controller.set_setting("pre_rebase_enabled", True, "kim")
        self.controller.tick()
        self.assertEqual(self.open_batch()["pre_rebase_state"], "conflict")
        self.assertEqual([t["kind"] for t in self.open_tasks(batch)], ["prepare"])
        # The preparation edits 102 (so the chain is rewritten) and reports an error it left.
        agent = ScriptedAgent(
            "preparer",
            "admin-worker",
            self.repo,
            self.root / "preparer",
            lambda _task: {
                f"{PROJECT}#102": Resolution(
                    {"Shared.lean": "line one\nline two by 102\nline three\n", "Extra.lean": "extra\n"},
                    explanation="Added Extra.",
                )
            },
        )
        tip = agent.produce(task)
        left = [{"path": "Extra.lean", "line": 1, "column": 1, "message": "unknown identifier `extra`"}]
        notes = json.dumps({"worker": "w", "remaining_errors": left})
        adoption = self.controller.submit_task(task.task_id, task.claim_token, tip, worker_notes=notes)
        self.assertTrue(adoption.accepted, adoption)
        prepared = self.open_batch()
        self.assertEqual(prepared["prepared_version"], prepared["version"])
        self.controller.tick()
        [pre_rebase] = self.open_tasks(prepared)
        head = self.controller.store.row("batches", {"state": "head"})
        self.assertEqual(
            (pre_rebase["kind"], pre_rebase["base"], pre_rebase["tip"], pre_rebase["onto"]),
            ("pre_rebase", prepared["base"], tip, head["tip"]),
            "replayed from the prepared chain",
        )
        diagnostics = loads(pre_rebase["diagnostics"])
        self.assertEqual([d["kind"] for d in diagnostics], ["conflict", "cross_batch", "prepare_errors"])
        self.assertEqual(
            (diagnostics[2]["task_id"], diagnostics[2]["resolution"], diagnostics[2]["errors"]),
            (task.task_id, "adopted", left),
        )
        background = self.controller.status()["open_batches"][0]["background"]
        self.assertEqual((background["active"]["kind"], background["waiting"]), ("pre_rebase", None))
        rebasing = self.controller.claim_task("w", "admin-worker")
        self.assertEqual(rebasing.kind, "pre_rebase")

    def test_a_pre_rebase_task_names_the_heads_tips_then_its_base_to_warm_from(self):
        self.conflicting_batch()
        batch = self.open_batch()
        head = self.controller.store.row("batches", {"state": "head"})
        # Earlier tips of the head, oldest first; one repeats and the current tip is never listed twice.
        earlier = ["1" * 40, "2" * 40, "3" * 40, "2" * 40, "4" * 40, "5" * 40]
        self.controller.store.execute("DELETE FROM batch_tips WHERE batch_id = ?", (head["id"],))
        for version, sha in enumerate(earlier):
            self.controller._record_tip(head["id"], version, sha, self.clock())
        self.controller._record_tip(head["id"], len(earlier), head["tip"], self.clock())
        self.controller.store.update("batches", {"id": head["id"]}, version=len(earlier))
        task = self.controller.claim_task("w", "admin-worker")
        self.assertEqual((task.kind, task.onto, task.batch_id), ("pre_rebase", head["tip"], batch["id"]))
        # Not the head's earlier tips: they can hold outputs of members it no longer has (decision 202).
        expected = [head["tip"], head["base"]]
        self.assertEqual(task.warm_revs, expected)
        self.assertEqual(task.to_dict()["warm_revs"], expected)

    def test_a_clean_preparation_hands_the_recorded_conflict_to_a_pre_rebase_task(self):
        self.controller.set_setting("prepare_min_members", 1, "kim")
        self.controller.set_setting("prepare_quiet_seconds", 0, "kim")
        self.conflicting_batch()
        batch = self.open_batch()
        task = self.controller.claim_task("w", "admin-worker")
        self.controller.release_task(task.task_id, task.claim_token, "prepared_clean")
        self.controller.tick()
        [pre_rebase] = self.open_tasks(batch)
        self.assertEqual((pre_rebase["kind"], pre_rebase["tip"]), ("pre_rebase", batch["tip"]))
        self.assertEqual([d["kind"] for d in loads(pre_rebase["diagnostics"])], ["conflict", "cross_batch"])

    def test_claimed_rebase_is_not_replaced_by_old_base_preparation(self):
        self.controller.set_setting("prepare_min_members", 2, "kim")
        self.controller.set_setting("prepare_quiet_seconds", 0, "kim")
        self.conflicting_batch()
        batch = self.open_batch()
        [pre_rebase] = self.open_tasks(batch)
        task = self.controller.claim_task("w", "admin-worker")
        self.controller.set_setting("prepare_min_members", 1, "kim")
        self.controller.tick()
        self.assertEqual([t["id"] for t in self.open_tasks(batch)], [pre_rebase["id"]])
        self.controller.release_task(task.task_id, task.claim_token, "artifacts_unavailable")
        self.controller.tick()
        self.assertEqual([t["id"] for t in self.open_tasks(batch)], [pre_rebase["id"]])

    def test_the_setting_turns_it_off(self):
        self.controller.set_setting("pre_rebase_enabled", False, "kim")
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        self.approve(102, {"B.lean": "b\n"})
        self.controller.tick()
        self.assertEqual(self.pre_rebased(), [])


class RebaseOrdering(ControllerCase):
    """Decision 153: the next batch is rebased once per handoff, onto the head's tip, not onto `main` first.

    R1: no rebase onto `main` for the next batch unless the head has failed CI. R2: none for the batch
    behind it in the handoff window (no head, or a head never dispatched). R3: the pre-rebase takes over
    an unclaimed rebase onto `main`, or one claimed less than `pre_rebase_takeover_seconds` ago."""

    def setUp(self):
        super().setUp()
        self.controller.set_setting("repair_concurrency", 3, "kim")
        # Every open batch is due for preparation, so one behind `main` is rebased there first unless a rule holds it.
        self.controller.set_setting("prepare_min_members", 1, "kim")
        self.controller.set_setting("prepare_quiet_seconds", 0, "kim")

    def open_batches(self):
        return self.controller.store.rows("batches", {"state": "open"}, order="id")

    def tasks(self, batch, kind, state=None):
        where = {"batch_id": batch["id"], "kind": kind}
        if state is not None:
            where["state"] = state
        return self.controller.store.rows("tasks", where, order="id")

    def land_head(self):
        self.github.complete_runs()
        for context in VERDICT_CONTEXTS:
            self.controller.handle_event("status", {"sha": self.github.runs[-1].head_sha, "context": context})
        self.controller.tick()  # promotes the head
        return self.controller.tick()  # observes the landing

    def test_r1_holds_the_next_batch_off_main_until_the_head_fails_ci(self):
        held = self.controller._successor_rebase_held
        self.assertTrue(held(None), "no head: the handoff window")
        head = self.failing_head()
        self.assertFalse(held(head), "after a source failure the head's repair may take hours")
        self.controller.set_setting("pre_rebase_enabled", False, "kim")
        self.assertFalse(held(None), "without pre-rebase a rebase onto main is the only one")

    def test_r1_no_rebase_onto_main_before_the_head_is_dispatched(self):
        """`main` moves while the head waits for dispatch: the head rebases, the next batch does not. Once
        the head is dispatched the next batch is rebased once, onto the head's tip."""
        self.controller.set_setting("publication_enabled", False, "kim")  # holds the head's dispatch
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        self.approve(102, {"Shared.lean": "line one\nline two by 102\nline three\n"})
        self.controller.tick()
        [batch] = self.open_batches()
        self.repo.advance_main({"Shared.lean": "line one\nline two on main\nline three\n"})
        self.controller.tick()
        self.controller.tick()
        head = self.controller._head()
        self.assertEqual(head["base"], self.repo.main_sha(), "the head itself is rebased")
        self.assertEqual(self.tasks(batch, "rebase_conflict"), [], "the next batch is not rebased onto main")
        self.assertEqual(self.controller.store.journal_entries("open-rebase-conflict"), [])
        self.controller.set_setting("publication_enabled", True, "kim")
        self.controller.tick()
        [task] = self.tasks(batch, "pre_rebase", "open")
        self.assertEqual(task["onto"], self.controller._head()["tip"])
        self.assertEqual(self.tasks(batch, "rebase_conflict"), [])

    def test_r2_no_rebase_onto_main_behind_the_next_batch_in_the_handoff_window(self):
        """Batches 465, 477 and 484: the head lands while the next batch is held by its claimed pre-rebase,
        and the batch behind it, now behind `main` and conflicting there, got a rebase onto `main` that
        then blocked its own pre-rebase for the whole of the next head's CI run. Now it waits, and is
        pre-rebased onto the new head's tip once that is dispatched."""
        self.controller.set_setting("open_batch_limit", 3, "kim")
        self.approve(101, {"Shared.lean": "line one\nline two by 101\nline three\n"})
        self.controller.tick()
        for number in (102, 103):  # each conflicts with the batches before it
            self.approve(number, {"Shared.lean": f"line one\nline two by {number}\nline three\n"})
            self.controller.tick()
        successor, behind = self.open_batches()
        resolved = "line one\nline two by 101 and 102\nline three\n"
        agent = ScriptedAgent(
            "w",
            "admin-worker",
            self.repo,
            self.root / "agent",
            lambda task: {f"{PROJECT}#102": Resolution({"Shared.lean": resolved}, explanation="Kept both edits.")},
        )
        task = agent.claim(self.controller)
        self.assertEqual((task.kind, task.batch_id), ("pre_rebase", successor["id"]))
        reasons = self.land_head()
        self.assertIsNone(self.controller._head(), "the seal waits for the claimed pre-rebase")
        self.assertNotEqual(self.controller.store.row("batches", {"id": behind["id"]})["base"], self.repo.main_sha())
        self.assertEqual(self.tasks(behind, "rebase_conflict"), [], "no rebase onto main in the handoff window")
        self.assertIn(
            f"open batch {behind['id']}: no rebase onto main until the head is dispatched (handoff window)", reasons
        )
        self.assertTrue(self.controller.submit_task(task.task_id, task.claim_token, agent.produce(task)).accepted)
        self.controller.tick()
        head = self.controller._head()
        self.assertEqual(head["id"], successor["id"])
        self.controller.tick()
        [pre_rebase] = self.tasks(behind, "pre_rebase", "open")
        self.assertEqual(pre_rebase["onto"], head["tip"], "one rebase per handoff, onto the head's tip")
        self.assertEqual(self.tasks(behind, "rebase_conflict"), [])

    def rebase_onto_main(self, *, claim_age=None, main_moves=False):
        """A dispatched head held back by `publication_enabled`, and an open batch with an open
        `rebase_conflict` task onto `main` (made before R1 and R2), claimed `claim_age` seconds before
        the head is dispatched when given. With `main_moves`, `main` moves past the task's target
        meanwhile."""
        self.controller.set_setting("publication_enabled", False, "kim")
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        self.approve(102, {"B.lean": "b\n"})
        self.controller.tick()
        [batch] = self.open_batches()
        task_id = self.controller._create_task(batch, "rebase_conflict", self.repo.main_sha(), [], self.clock())
        claimed = None
        if claim_age is not None:
            claimed = self.controller.claim_task("w", "admin-worker")
            self.assertEqual(claimed.task_id, task_id)
            for _ in range(int(claim_age // 600)):
                self.clock.advance(600)
                self.controller.renew_task(claimed.task_id, claimed.claim_token)
            self.clock.advance(claim_age % 600)
        if main_moves:
            self.repo.advance_main({"Elsewhere.lean": "x\n"})
            self.controller.tick()  # the head is rebased onto it
        self.controller.set_setting("publication_enabled", True, "kim")
        reasons = self.controller.tick()
        return batch, self.controller.store.row("tasks", {"id": task_id}), claimed, reasons

    def assert_taken_over(self, batch, task, claimed):
        self.assertEqual((task["state"], task["resolution"]), ("superseded", "pre-rebase-first"))
        [entry] = self.controller.store.journal_entries("rebase-taken-over", batch["id"])
        self.assertEqual((entry["detail"]["task_id"], entry["detail"]["claimed"]), (task["id"], claimed))
        self.assertEqual(
            [e["detail"]["onto"] for e in self.controller.store.journal_entries("pre-rebased", batch["id"])],
            [self.controller._head()["tip"]],
        )

    def test_r3_an_unclaimed_rebase_onto_main_is_taken_over(self):
        batch, task, _, _ = self.rebase_onto_main()
        self.assert_taken_over(batch, task, False)

    def test_r3_a_rebase_onto_main_claimed_recently_is_taken_over_and_its_claim_released(self):
        """1401 (17 s old) and 1446 (40 s old) would have been taken over."""
        batch, task, claimed, _ = self.rebase_onto_main(claim_age=300)
        self.assert_taken_over(batch, task, True)
        claim = self.controller.store.row("claims", {"token": claimed.claim_token})
        self.assertEqual(claim["release_reason"], "superseded")
        with self.assertRaises(TaskError):
            self.controller.renew_task(claimed.task_id, claimed.claim_token)

    def test_r3_a_rebase_onto_main_claimed_longer_runs_to_the_end(self):
        batch, task, claimed, reasons = self.rebase_onto_main(claim_age=1260)
        self.assertEqual(task["state"], "open")
        self.assertIn(f"open batch {batch['id']} waits for its rebase onto main", reasons)
        self.assertEqual(self.controller.store.journal_entries("rebase-taken-over"), [])
        self.assertEqual(self.controller.store.journal_entries("pre-rebased", batch["id"]), [])
        self.controller.renew_task(claimed.task_id, claimed.claim_token)  # still its owner's

    def test_r3_an_old_claim_on_a_rebase_onto_a_main_that_has_moved_is_taken_over(self):
        batch, task, claimed, _ = self.rebase_onto_main(claim_age=1260, main_moves=True)
        self.assertNotEqual(task["onto"], self.controller._canonical)
        self.assert_taken_over(batch, task, True)
        late = self.controller.submit_task(claimed.task_id, claimed.claim_token, claimed.tip)
        self.assertEqual((late.accepted, late.reason), (False, "claim-superseded"))
        self.assertEqual(self.repo_ref(late.retained_ref), claimed.tip, "a submission under way is kept, not adopted")

    def test_r3_with_takeover_seconds_0_an_outdated_claimed_rebase_is_still_taken_over(self):
        self.controller.set_setting("pre_rebase_takeover_seconds", 0, "kim")
        batch, task, _, _ = self.rebase_onto_main(claim_age=300, main_moves=True)
        self.assert_taken_over(batch, task, True)

    def repo_ref(self, ref):
        return chain.git(self.controller.clone, "rev-parse", ref).strip()


class Tasks(ControllerCase):
    def test_a_lost_submission_response_replays_the_receipt_without_adoption(self):
        head = self.failing_head()
        task = self.controller.claim_task("worker-1", "admin-worker")
        first = self.controller.submit_task(task.task_id, task.claim_token, head["tip"])
        self.assertTrue(first.accepted)
        count = len(self.controller.store.rows("submissions"))
        version = self.controller.store.row("batches", {"id": head["id"]})["version"]
        restarted = reopen_controller(self.root, self.github, self.repo, self.clock)
        self.addCleanup(restarted.store.close)
        replay = restarted.submit_task(task.task_id, task.claim_token, head["tip"])
        self.assertTrue(replay.accepted)
        self.assertEqual(replay.reason, "already-adopted")
        self.assertEqual(len(restarted.store.rows("submissions")), count)
        self.assertEqual(restarted.store.row("batches", {"id": head["id"]})["version"], version)
        stale = restarted.submit_task(task.task_id, task.claim_token, head["base"])
        self.assertFalse(stale.accepted)

    def test_the_heads_repair_task_warms_from_its_tips_then_its_base_and_main(self):
        head = self.failing_head()
        # Earlier tips of the head, oldest first; one repeats and the current tip is never listed twice.
        earlier = ["1" * 40, "2" * 40, "3" * 40, "2" * 40, "4" * 40, "5" * 40]
        self.controller.store.execute("DELETE FROM batch_tips WHERE batch_id = ?", (head["id"],))
        for version, sha in enumerate(earlier):
            self.controller._record_tip(head["id"], version, sha, self.clock())
        self.controller._record_tip(head["id"], len(earlier), head["tip"], self.clock())
        self.controller.store.update("batches", {"id": head["id"]}, version=len(earlier))
        self.controller.store.update("tasks", {"batch_id": head["id"], "state": "open"}, batch_version=len(earlier))
        self.controller._canonical = "c" * 40
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.assertEqual((task.kind, task.tip), ("repair", head["tip"]))
        expected = [head["tip"], "5" * 40, "4" * 40, "2" * 40, "3" * 40, head["base"], "c" * 40]
        self.assertEqual(task.warm_revs, expected)
        self.assertEqual(task.to_dict()["warm_revs"], expected)

    def test_task_record_carries_members_diagnostics_refs_and_instruction(self):
        head = self.failing_head()
        self.assertIsNone(self.controller.claim_task("w", "nobody"))
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.assertEqual(task.kind, "repair")
        self.assertEqual(
            (task.batch_id, task.batch_version, task.base, task.tip, task.onto),
            (head["id"], head["version"], head["base"], head["tip"], head["base"]),
        )
        self.assertEqual(task.diagnostics, [{"kind": "compiler", "module": "M.lean", "message": "boom"}])
        self.assertEqual(task.members[0].number, 101)
        self.assertEqual(task.members[0].retained_ref, f"refs/tauceti-queue/inputs/101/{task.members[0].accepted_head}")
        self.assertIn(f"refs/tauceti-queue/batches/{head['id']}/v{head['version']}", task.retained_refs)
        self.assertEqual(task.instruction, AGENT_INSTRUCTION)
        self.assertEqual(task.expires_at, self.clock() + self.controller.setting("claim_ttl_seconds"))
        json.dumps(task.to_dict())
        status = self.controller.status()["head"]
        self.assertEqual(status["claim"]["worker"], "worker-1")
        self.assertEqual(status["task"]["active_claims"][0]["worker"], "worker-1")

    def test_task_api_errors(self):
        head = self.failing_head()
        with self.assertRaises(TaskError) as caught:
            self.controller.renew_task(99, "x")
        self.assertEqual(caught.exception.code, "unknown-claim")
        task = self.controller.claim_task("worker-1", "admin-worker")
        with self.assertRaises(TaskError):
            self.controller.renew_task(task.task_id, "wrong-token")
        with self.assertRaises(TaskError):
            self.controller.submit_task(99, task.claim_token, head["tip"])
        with self.assertRaises(TaskError):
            self.controller.submit_task(task.task_id, "wrong-token", head["tip"])
        # Admin permission revoked between claim and submit (the cached answer forgotten).
        self.github.admins.discard("admin-worker")
        self.controller.admins.invalidate("admin-worker")
        result = self.controller.submit_task(task.task_id, task.claim_token, head["tip"])
        self.assertEqual(result.reason, "not-authorized")
        self.github.admins.add("admin-worker")
        self.controller.admins.invalidate("admin-worker")
        # An unchanged chain resubmitted is a valid (if pointless) adoption: nothing edited.
        result = self.controller.submit_task(task.task_id, task.claim_token, head["tip"])
        self.assertTrue(result.accepted)
        self.assertEqual(result.provenance, {f"{PROJECT}#101": "clean"})

    def test_admin_answers_are_cached_and_served_stale_during_an_outage(self):
        head = self.failing_head()

        def checks():
            return [c for c in self.github.calls if c[0] == "repository_admin"]

        self.assertIsNotNone(self.controller.claim_task("worker-1", "admin-worker"))
        self.assertIsNone(self.controller.claim_task("worker-2", "admin-worker"), "refused by concurrency")
        self.assertEqual(len(checks()), 1, "one GitHub call per login, not per claim")
        self.assertIsNone(self.controller.claim_task("worker-3", "stranger"))
        self.assertIsNone(self.controller.claim_task("worker-3", "stranger"))
        self.assertEqual(len(checks()), 2, "a refusal is cached too")
        # Seven hours on every answer has expired and GitHub is rate limited: the stale answers
        # stand, and a login never checked before is neither granted nor refused as a non-admin.
        self.clock.advance(7 * 3600)
        self.github.unavailable = "rate limited for 2400s"
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.assertIsNotNone(task, "the stale admin answer keeps the worker claiming")
        self.assertEqual(len(checks()), 3, "the refresh was attempted")
        self.assertIsNone(self.controller.claim_task("worker-3", "stranger"))
        self.assertIsNone(self.controller.claim_task("worker-4", "newcomer"))
        refusals = self.controller.store.journal_entries("claim-refused")
        self.assertEqual(refusals[-2]["detail"]["reason"], "not-admin")
        self.assertEqual(refusals[-1]["detail"]["reason"], "github-unavailable")
        result = self.controller.submit_task(task.task_id, task.claim_token, head["tip"])
        self.assertTrue(result.accepted, "the submission's admin check serves the same stale answer")

    def test_the_local_worker_login_claims_and_submits_without_a_github_admin_read(self):
        head = self.failing_head()
        self.controller.local_worker_login = "tauceti-queue[bot]"
        self.github.unavailable = "rate limited for 2400s"
        task = self.controller.claim_task("worker-1", "tauceti-queue[bot]")
        self.assertIsNotNone(task, "the server resolves this login only from a bearer signed with the App's key")
        self.assertTrue(self.controller.submit_task(task.task_id, task.claim_token, head["tip"]).accepted)
        self.assertEqual([c for c in self.github.calls if c[0] == "repository_admin"], [])

    def test_admin_answers_survive_a_restart_during_an_outage(self):
        self.failing_head()
        self.assertIsNotNone(self.controller.claim_task("worker-1", "admin-worker"))
        self.assertIsNone(self.controller.claim_task("worker-3", "stranger"))
        rows = {row["key"]: row["value"] for row in self.controller.store.cached_identities("admin")}
        self.assertEqual(rows, {"admin-worker": True, "stranger": False})
        # Restarted seven hours on (the claim and every fresh answer expired) with GitHub rate limited.
        self.clock.advance(7 * 3600)
        self.github.unavailable = "rate limited for 2400s"
        restarted = reopen_controller(self.root, self.github, self.repo, self.clock)
        self.addCleanup(restarted.store.close)
        self.assertIsNotNone(restarted.claim_task("worker-2", "admin-worker"), "the stored admin answer stands")
        self.assertIsNone(restarted.claim_task("worker-3", "stranger"))
        self.assertEqual(restarted.store.journal_entries("claim-refused")[-1]["detail"]["reason"], "not-admin")
        # An answer GitHub has not confirmed for the maximum age is not served.
        self.clock.advance(8 * 86400)
        again = reopen_controller(self.root, self.github, self.repo, self.clock)
        self.addCleanup(again.store.close)
        self.assertIsNone(again._repository_admin("admin-worker"))
        self.assertEqual(again.store.cached_identities("admin"), [])

    def test_invalid_chains_are_rejected_with_the_tool_violations(self):
        head = self.failing_head()
        task = self.controller.claim_task("worker-1", "admin-worker")
        # A chain that drops the member (tip == base) fails validation: count mismatch.
        result = self.controller.submit_task(task.task_id, task.claim_token, head["base"])
        self.assertEqual(result.reason, "invalid-chain")
        self.assertIn("count-mismatch", {v["code"] for v in result.violations})
        # A chain with an extra commit for an unknown PR.
        stranger = chain.Member(PROJECT, 999, head["base"], title="not a member")
        built = chain.build(self.repo.clone, head["tip"], [stranger], chain_id="stranger")
        result = self.controller.submit_task(task.task_id, task.claim_token, built.tip)
        self.assertEqual(result.reason, "invalid-chain")
        self.assertIn("unknown-member", {v["code"] for v in result.violations})
        self.assertEqual(self.controller.status()["counters"]["chain_validation_failures"], 2)
        self.assertTrue(any("failed validation 2 times" in a for a in self.controller.status()["alerts"]))
        # A commit whose message lost the prior text.
        commits = chain.chain_commits(self.repo.clone, head["base"], head["tip"])
        rewritten = chain.commit_tree(
            self.repo.clone,
            commits[0].tree,
            head["base"],
            f"rewritten\n\nSource-PR: {PROJECT}#101\nAccepted-Head: {commits[0].accepted_head}\n",
            ("a", "a@x"),
        )
        result = self.controller.submit_task(task.task_id, task.claim_token, rewritten)
        self.assertEqual(result.reason, "invalid-chain")
        self.assertIn("message-not-preserved", {v["code"] for v in result.violations})
        self.controller.tick()  # the retention push is an outbox side effect
        self.assertEqual(
            self.repo.rev_parse(f"refs/tauceti-queue/batches/{head['id']}/submissions/{rewritten}"),
            rewritten,
            "rejected chains stay retained",
        )
        self.assertEqual(self.controller.store.row("batches", {"id": head["id"]})["version"], head["version"])

    def test_idle_capacity_never_duplicates_a_held_head_task(self):
        self.controller.set_setting("repair_concurrency", 8, "t")
        self.github.admins.add("second-admin")
        self.failing_head()
        one = ScriptedAgent(
            "one",
            "admin-worker",
            self.repo,
            self.root / "one",
            lambda t: {f"{PROJECT}#101": Resolution({"A.lean": "one\n"}, explanation="One.")},
        )
        two = ScriptedAgent(
            "two",
            "second-admin",
            self.repo,
            self.root / "two",
            lambda t: {f"{PROJECT}#101": Resolution({"A.lean": "two\n"}, explanation="Two.")},
        )
        task_one = one.claim(self.controller)
        self.assertIsNotNone(task_one)
        self.assertIsNone(two.claim(self.controller))
        self.assertIsNone(one.claim(self.controller), "a repeated claim request cannot duplicate its own work")
        self.assertEqual(len(self.controller._active_task_claims()), 1)
        tip_one = one.produce(task_one)
        self.assertTrue(self.controller.submit_task(task_one.task_id, task_one.claim_token, tip_one).accepted)
        self.assertEqual(
            self.repo.file_at(self.controller.store.row("batches", {"state": "head"})["tip"], "A.lean"), "one\n"
        )

    def test_simultaneous_claim_requests_assign_one_owner_with_spare_capacity(self):
        self.controller.set_setting("repair_concurrency", 8, "t")
        self.failing_head()
        barrier = threading.Barrier(2)
        admin = self.controller._repository_admin

        def together(login):
            allowed = admin(login)
            barrier.wait(timeout=5)
            return allowed

        self.controller._repository_admin = together
        results, errors = [], []

        def claim(worker):
            try:
                results.append(self.controller.claim_task(worker, "admin-worker"))
            except BaseException as error:
                errors.append(error)

        threads = [threading.Thread(target=claim, args=(worker,)) for worker in ("one", "two")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(sum(task is not None for task in results), 1)
        self.assertEqual(len(self.controller._active_task_claims()), 1)
        [task] = self.controller.store.rows("tasks", {"state": "open"})
        self.assertEqual(task["claims"], 1)
        self.assertEqual(len(self.controller.store.journal_entries("claimed")), 1)

    def test_restart_preserves_owner_and_renewal_then_release_or_expiry_allows_replacement(self):
        self.controller.set_setting("repair_concurrency", 8, "t")
        self.failing_head()
        first = self.controller.claim_task("one", "admin-worker")
        self.controller.store.close()
        self.controller = reopen_controller(self.root, self.github, self.repo, self.clock)
        self.addCleanup(self.controller.store.close)
        self.assertIsNone(self.controller.claim_task("two", "admin-worker"))
        self.clock.advance(self.controller.setting("claim_ttl_seconds") - 1)
        renewed = self.controller.renew_task(first.task_id, first.claim_token)
        self.clock.advance(2)
        self.assertIsNone(self.controller.claim_task("two", "admin-worker"), "renewed owner still holds the task")
        self.assertGreater(renewed, self.clock())
        self.controller.release_task(first.task_id, first.claim_token, "worker-stopped")
        second = self.controller.claim_task("two", "admin-worker")
        self.assertEqual(second.task_id, first.task_id)
        self.assertNotEqual(second.claim_token, first.claim_token)
        with self.assertRaisesRegex(TaskError, "claim-superseded"):
            self.controller.renew_task(first.task_id, first.claim_token)
        self.clock.advance(self.controller.setting("claim_ttl_seconds"))
        third = self.controller.claim_task("three", "admin-worker")
        self.assertEqual(third.task_id, first.task_id)
        self.assertNotEqual(third.claim_token, second.claim_token)
        self.assertEqual(len(self.controller._active_task_claims()), 1)
        with self.assertRaisesRegex(TaskError, "claim-expired"):
            self.controller.renew_task(second.task_id, second.claim_token)

    def test_replacing_a_task_cannot_assign_another_worker_to_its_held_batch(self):
        self.controller.set_setting("repair_concurrency", 8, "t")
        head = self.failing_head()
        first = self.controller.claim_task("one", "admin-worker")
        replacement = self.controller._create_task(head, "repair", head["base"], [], self.clock())
        self.assertNotEqual(replacement, first.task_id)
        self.assertIsNone(self.controller.claim_task("two", "admin-worker"), "ownership is per batch, not task id")
        self.controller.release_task(first.task_id, first.claim_token, "worker-stopped")
        self.assertEqual(self.controller.claim_task("two", "admin-worker").task_id, replacement)


class Preparation(ControllerCase):
    """`prepare` tasks: an open batch is built and repaired on its own base while the head is in CI."""

    def setUp(self):
        super().setUp()
        # Exercise the own-base fallback when intended-parent preparation is disabled.
        self.controller.set_setting("pre_rebase_enabled", False, "t")
        self.controller.set_setting("prepare_min_members", 3, "t")
        # Background claims leave one slot for head work: with 1 there are none.
        self.controller.set_setting("repair_concurrency", 2, "t")

    def open_batch(self, numbers=(201, 202, 203)):
        """A head waiting on CI and an open batch of `numbers` behind it."""
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        self.assertEqual(self.controller.status()["head"]["stage"], "ci")
        for number in numbers:
            self.approve(number, {f"P{number}.lean": f"{number}\n"})
        self.controller.tick()
        return self.controller.store.row("batches", {"state": "open"})

    def prepare_tasks(self, state="open"):
        """The own-base preparations (`PreRebasedPreparation` covers those of the pre-rebased chain)."""
        return self.controller.store.rows(
            "tasks", {"kind": "prepare", "state": state, "pre_rebase_source": None}, order="id"
        )

    def quiet(self):
        self.clock.advance(self.controller.setting("prepare_quiet_seconds"))
        self.controller.tick()

    def land_head(self):
        self.github.complete_runs()
        for context in VERDICT_CONTEXTS:
            self.controller.handle_event("status", {"sha": self.github.runs[-1].head_sha, "context": context})
        self.controller.tick()  # observes the verdict and promotes
        self.controller.tick()  # seals the next head

    def test_a_prepare_task_names_the_batchs_previous_tips_then_its_base_to_warm_from(self):
        batch = self.open_batch()
        tips = [
            row["tip"]
            for row in self.controller.store.rows("batch_tips", {"batch_id": batch["id"]}, order="version DESC")
        ]
        self.assertEqual(tips[0], batch["tip"])
        self.assertGreaterEqual(len(tips), 3, "one tip per member inserted")
        self.quiet()
        [row] = self.prepare_tasks()
        task = self.controller.claim_task("w", "admin-worker")
        self.assertEqual((task.task_id, task.kind), (row["id"], "prepare"))
        self.assertEqual(task.warm_revs, [*tips[1:5], batch["base"]])
        self.assertNotIn(batch["tip"], task.warm_revs)

    def test_a_quiet_open_batch_gets_one_prepare_task_on_its_own_base(self):
        self.assertTrue(DEFAULT_SETTINGS["prepare_open_batches"])
        self.assertEqual(
            (DEFAULT_SETTINGS["prepare_min_members"], DEFAULT_SETTINGS["prepare_quiet_seconds"]), (20, 600)
        )
        batch = self.open_batch()
        self.assertEqual(self.prepare_tasks(), [], "not before the quiet period")
        self.clock.advance(self.controller.setting("prepare_quiet_seconds") - 1)
        self.controller.tick()
        self.assertEqual(self.prepare_tasks(), [])
        self.quiet()
        self.controller.tick()
        tasks = self.prepare_tasks()
        self.assertEqual(len(tasks), 1, "at most one open prepare task per open batch")
        task = tasks[0]
        head = self.controller.store.row("batches", {"state": "head"})
        self.assertEqual(
            (task["batch_id"], task["batch_version"], task["base"], task["tip"], task["onto"]),
            (batch["id"], batch["version"], batch["base"], batch["tip"], batch["base"]),
        )
        self.assertNotEqual(task["tip"], head["tip"], "never stacked on the head")
        self.assertEqual(loads(task["diagnostics"]), [])
        status = self.controller.status()
        summary = status["open_batches"][0]
        self.assertEqual(summary["prepare_task"]["task_id"], task["id"])
        self.assertEqual((summary["prepared_version"], summary["prepared"]), (None, False))
        self.assertEqual([t["kind"] for t in status["tasks"]], ["prepare"])
        self.assertEqual(status["open_batch"]["prepare_task"]["kind"], "prepare")
        self.assertEqual(status["counters"]["tasks_prepare"], 1)
        claimed = self.controller.claim_task("worker-1", "admin-worker")
        self.assertEqual((claimed.kind, claimed.batch_id, claimed.tip), ("prepare", batch["id"], batch["tip"]))
        self.assertEqual(claimed.extra["renew_after"], 15, "background checks promptly yield for head handoff")
        self.assertIsNone(self.controller.claim_task("worker-2", "admin-worker"), "within repair_concurrency")

    def test_an_open_batch_behind_main_is_replayed_onto_it_before_it_is_prepared(self):
        batch = self.open_batch()
        main = self.repo.advance_main({"Admin.lean": "x\n"})
        self.quiet()
        self.controller.tick()
        [task] = self.prepare_tasks()
        rebased = self.controller.store.row("batches", {"id": batch["id"]})
        self.assertEqual((rebased["base"], rebased["version"]), (main, batch["version"] + 1))
        self.assertEqual((task["base"], task["onto"], task["tip"]), (main, main, rebased["tip"]))
        self.assertEqual(task["batch_version"], rebased["version"])
        self.assertEqual(
            sorted(c.source_pr for c in chain.chain_commits(self.controller.clone, main, rebased["tip"])),
            [f"{PROJECT}#201", f"{PROJECT}#202", f"{PROJECT}#203"],
        )
        self.assertEqual(len(self.controller.store.journal_entries("open-rebased")), 1)

    def test_an_unclaimed_preparation_on_a_base_main_moved_past_is_superseded_and_not_offered(self):
        self.open_batch()
        self.quiet()
        [stale] = self.prepare_tasks()
        main = self.repo.advance_main({"Admin.lean": "x\n"})
        self.controller.set_setting("prepare_open_batches", False, "t")
        self.controller.tick()
        self.assertEqual(self.controller.store.row("tasks", {"id": stale["id"]})["resolution"], "base-behind")
        self.assertEqual(self.prepare_tasks(), [], "the setting off: no new preparation")
        self.controller.set_setting("prepare_open_batches", True, "t")
        self.controller.tick()
        [task] = self.prepare_tasks()
        self.assertEqual(task["base"], main)

    def test_an_open_batch_whose_replay_onto_main_conflicts_is_not_prepared_on_its_old_base(self):
        batch = self.open_batch()
        main = self.repo.advance_main({"P201.lean": "main's own\n"})
        self.quiet()
        self.controller.tick()
        self.assertEqual(self.prepare_tasks(), [])
        self.assertEqual(self.controller.store.row("batches", {"id": batch["id"]})["base"], batch["base"])
        [task] = self.controller.store.rows("tasks", {"batch_id": batch["id"], "state": "open"})
        self.assertEqual((task["kind"], task["onto"]), ("rebase_conflict", main))
        [diagnostic] = loads(task["diagnostics"])
        self.assertEqual(diagnostic["source_pr"], f"{PROJECT}#201")
        self.controller.tick()
        self.assertEqual(len(self.controller.store.journal_entries("open-rebase-conflict")), 1, "replayed once")
        self.assertTrue(
            any("waits for a worker to resolve its rebase onto main" in r for r in self.controller.status()["reasons"])
        )

    def test_a_conflict_recorded_before_the_background_rebase_existed_still_gets_its_task(self):
        batch = self.open_batch()
        main = self.repo.advance_main({"P201.lean": "main's own\n"})
        self.controller._set_state(
            f"open_rebase_conflict:{batch['id']}",
            {"version": batch["version"], "onto": main, "source_pr": f"{PROJECT}#201"},
        )
        self.quiet()
        self.controller.tick()
        [task] = self.controller.store.rows("tasks", {"batch_id": batch["id"], "state": "open"})
        self.assertEqual((task["kind"], task["onto"]), ("rebase_conflict", main))

    def test_small_batches_and_the_setting_turned_off_get_no_prepare_task(self):
        self.controller.set_setting("prepare_min_members", 4, "t")
        self.open_batch()
        self.quiet()
        self.assertEqual(self.prepare_tasks(), [])
        self.controller.set_setting("prepare_min_members", 3, "t")
        self.controller.set_setting("prepare_open_batches", False, "t")
        self.controller.tick()
        self.assertEqual(self.prepare_tasks(), [])
        self.controller.set_setting("prepare_open_batches", True, "t")
        self.controller.tick()
        self.assertEqual(len(self.prepare_tasks()), 1)

    def fail_head(self):
        head = self.controller.store.row("batches", {"state": "head"})
        self.github.runs[-1].verdict = "fail"
        self.github.runs[-1].diagnostics = [{"kind": "compiler", "module": "M.lean", "message": "boom"}]
        self.github.complete_runs()
        self.controller.handle_event("status", {"sha": head["tip"], "context": "build"})
        self.controller.tick()
        return head

    def test_a_running_preparation_is_not_superseded_and_a_head_task_is_claimed_at_once(self):
        self.open_batch()
        self.quiet()
        preparation = self.controller.claim_task("worker-1", "admin-worker")
        self.assertEqual(preparation.kind, "prepare")
        self.assertIsNone(self.controller.claim_task("worker-2", "admin-worker"), "the last slot is the head's")
        self.fail_head()
        self.assertEqual([t["id"] for t in self.prepare_tasks()], [preparation.task_id])
        self.controller.renew_task(preparation.task_id, preparation.claim_token)
        repair = self.controller.claim_task("worker-2", "admin-worker")
        self.assertEqual(repair.kind, "repair", "head work never waits behind background work")
        self.assertIsNone(self.controller.claim_task("worker-3", "admin-worker"))

    def test_with_concurrency_one_a_preparation_is_never_claimed(self):
        self.controller.set_setting("repair_concurrency", 1, "t")
        self.open_batch()
        self.quiet()
        self.assertEqual(len(self.prepare_tasks()), 1)
        self.assertIsNone(self.controller.claim_task("worker-1", "admin-worker"), "no background claims at 1")
        self.fail_head()
        self.quiet()
        self.assertEqual(len(self.prepare_tasks()), 1, "still open beside the head's task")
        self.assertEqual(self.controller.claim_task("worker-1", "admin-worker").kind, "repair")
        self.assertIsNone(self.controller.claim_task("worker-2", "admin-worker"))

    def test_a_preparation_is_created_and_claimed_while_the_head_has_a_task(self):
        batch = self.open_batch()
        head = self.fail_head()
        self.quiet()
        [task] = self.prepare_tasks()
        self.assertEqual(task["batch_id"], batch["id"])
        self.controller.set_setting("repair_concurrency", 2, "t")
        first = self.controller.claim_task("worker-1", "admin-worker")
        self.assertEqual((first.kind, first.batch_id), ("repair", head["id"]), "the head's task is claimed first")
        second = self.controller.claim_task("worker-2", "admin-worker")
        self.assertEqual((second.kind, second.batch_id), ("prepare", batch["id"]), "a second worker prepares")
        self.assertIsNone(self.controller.claim_task("worker-3", "admin-worker"), "two claims in total")
        result = self.controller.submit_task(second.task_id, second.claim_token, batch["tip"])
        self.assertTrue(result.accepted, "adopted while the head is being repaired")
        self.assertEqual(self.controller.store.row("tasks", {"id": first.task_id})["state"], "open")

    def test_claims_are_ordered_by_kind_priority_then_age(self):
        batch = self.open_batch()
        self.quiet()
        head = self.controller.store.row("batches", {"state": "head"})
        # A head task created after the preparation still comes first.
        self.clock.advance(5)
        self.controller._create_task(head, "repair", head["base"], [], self.clock())
        self.controller.set_setting("repair_concurrency", 3, "t")
        first = self.controller.claim_task("worker-1", "admin-worker")
        self.assertEqual((first.kind, first.batch_id), ("repair", head["id"]))
        second = self.controller.claim_task("worker-2", "admin-worker")
        self.assertEqual((second.kind, second.batch_id), ("prepare", batch["id"]))
        third = self.controller.claim_task("worker-3", "admin-worker")
        self.assertIsNone(third, "unused capacity cannot duplicate either batch's work")
        self.assertIsNone(self.controller.claim_task("worker-4", "admin-worker"))

    def test_the_submission_adopts_repaired_commits_and_keeps_the_batch_open(self):
        batch = self.open_batch()
        self.quiet()
        agent = ScriptedAgent(
            "preparer",
            "admin-worker",
            self.repo,
            self.root / "preparer",
            lambda task: {f"{PROJECT}#202": Resolution({"P202.lean": "fixed\n"}, explanation="Fixed P202.")},
        )
        result = agent.run(self.controller)
        self.assertTrue(result.accepted, result)
        after = self.controller.store.row("batches", {"id": batch["id"]})
        self.assertEqual(after["state"], "open")
        self.assertEqual(after["version"], batch["version"] + 1)
        self.assertEqual(after["prepared_version"], after["version"])
        self.assertEqual((after["base"], after["tip"]), (batch["base"], result.tip))
        members = {m["number"]: m for m in self.controller.members(batch["id"])}
        self.assertEqual(members[202]["provenance"], "edited")
        self.assertIn("Fixed P202.", members[202]["explanation"])
        self.assertEqual(members[201]["provenance"], "clean")
        self.assertEqual(self.repo.file_at(after["tip"], "P202.lean"), "fixed\n")
        status = self.controller.status()
        self.assertTrue(status["open_batches"][0]["prepared"])
        self.assertEqual(status["counters"]["prepares_adopted"], 1)
        self.quiet()
        self.assertEqual(self.prepare_tasks(), [], "prepared at its current version")
        # A new member makes the batch eligible again once it is quiet.
        self.approve(204, {"P204.lean": "204\n"})
        self.controller.tick()
        self.assertEqual(self.prepare_tasks(), [])
        self.quiet()
        self.assertEqual(len(self.prepare_tasks()), 1)

    def test_insertion_into_a_batch_under_preparation_goes_to_the_next_batch(self):
        batch = self.open_batch()
        self.quiet()
        preparation = self.controller.claim_task("worker-1", "admin-worker")
        self.approve(301, {"P301.lean": "301\n"})
        reasons = self.controller.tick()
        self.assertIn(f"open batch {batch['id']} is being prepared; insertion uses the next one", reasons)
        row = self.controller.input_for(PROJECT, 301)
        self.assertEqual(row["state"], "inserted")
        self.assertNotEqual(row["batch_id"], batch["id"])
        self.assertEqual(self.controller.store.row("batches", {"id": batch["id"]})["version"], batch["version"])
        self.assertEqual([b["id"] for b in self.controller.batches("open")], [batch["id"], row["batch_id"]])
        result = self.controller.submit_task(preparation.task_id, preparation.claim_token, batch["tip"])
        self.assertTrue(result.accepted, "the preparation still applies to its unchanged batch")

    def test_a_landed_heads_tips_are_candidates_for_the_next_head_and_its_preparations(self):
        """Production batch 3: head 2 landed as a new `main` commit the public cache did not yet
        hold, and its published tip was the nearest tree for the next head and the batches behind it."""
        first = self.open_batch()
        landed = self.controller.store.row("batches", {"state": "head"})
        self.land_head()
        landed = self.controller.store.row("batches", {"id": landed["id"]})
        self.assertEqual(landed["state"], "landed")
        # The fixture lands by fast-forward; in production the landed tip and the `main` commit differ.
        published, earlier = "a" * 40, "b" * 40
        self.controller._record_tip(landed["id"], landed["version"] + 2, published, self.clock())
        self.controller._record_tip(landed["id"], landed["version"] + 1, earlier, self.clock())
        landed_tips = [
            row["tip"]
            for row in self.controller.store.rows("batch_tips", {"batch_id": landed["id"]}, order="version DESC")
        ]
        self.assertEqual(landed_tips[:2], [published, earlier])
        # Only the tip it landed as is listed (decision 202): its earlier tips may hold outputs of
        # members that never landed.
        self.controller.store.update("batches", {"id": landed["id"]}, tip=published)
        landed_tips = [published]
        head = self.controller.store.row("batches", {"state": "head"})
        self.assertEqual(head["id"], first["id"])
        revs = self.controller._repair_outputs_revs(head)
        own = self.controller._previous_tips(head)
        expected: list[str] = []
        for sha in [*own, *landed_tips, head["base"], self.controller._canonical]:
            if sha and sha != head["tip"] and sha not in expected:
                expected.append(sha)
        self.assertEqual(revs, expected, "the head's tips, then the landed head's, then the base and main")
        self.assertNotIn(earlier, revs)
        batch = self.open_batch_behind((401, 402, 403))
        tips = [
            row["tip"]
            for row in self.controller.store.rows("batch_tips", {"batch_id": batch["id"]}, order="version DESC")
        ]
        self.quiet()
        [row] = self.prepare_tasks()
        task = self.controller.claim_task("w", "admin-worker")
        self.assertEqual((task.task_id, task.kind), (row["id"], "prepare"))
        expected = []
        for sha in [*tips[1:5], *landed_tips, batch["base"]]:
            if sha not in expected:
                expected.append(sha)
        self.assertEqual(task.warm_revs, expected, "the batch's tips, then the landed head's, then the base")
        self.assertEqual(task.warm_revs[-2:], [published, batch["base"]])

    def open_batch_behind(self, numbers):
        """An open batch of `numbers` behind the current head."""
        for number in numbers:
            self.approve(number, {f"P{number}.lean": f"{number}\n"})
        self.controller.tick()
        return self.controller.store.row("batches", {"state": "open"})

    def test_sealing_waits_for_prepared_edits_and_the_owner_can_renew_after_main_advances(self):
        batch = self.open_batch()
        self.quiet()
        agent = ScriptedAgent(
            "preparer",
            "admin-worker",
            self.repo,
            self.root / "preparer",
            lambda _: {f"{PROJECT}#202": Resolution({"P202.lean": "fixed\n"}, explanation="Fixed P202.")},
        )
        preparation = agent.claim(self.controller)
        prepared_tip = agent.produce(preparation)
        self.land_head()
        self.assertNotEqual(self.repo.main_sha(), preparation.base)
        self.assertIsNone(self.controller._head())
        self.assertEqual(self.controller.store.row("batches", {"id": batch["id"]})["state"], "open")
        self.assertIn(f"open batch {batch['id']} is claimed; sealing waits for the release", self.controller.tick())
        self.controller.renew_task(preparation.task_id, preparation.claim_token)
        self.assertIsNone(self.controller.claim_task("second-worker", "admin-worker"))
        self.approve(301, {"P301.lean": "301\n"})
        self.controller.tick()
        self.assertNotEqual(self.controller.input_for(PROJECT, 301)["batch_id"], batch["id"])
        self.assertEqual(self.controller.store.row("batches", {"id": batch["id"]})["version"], batch["version"])
        result = self.controller.submit_task(preparation.task_id, preparation.claim_token, prepared_tip)
        self.assertTrue(result.accepted, result)
        self.assertEqual(self.controller._open_batch()["prepared_version"], result.version)
        self.controller.tick()
        sealed = self.controller.store.row("batches", {"id": batch["id"]})
        self.assertEqual((sealed["state"], sealed["base"]), ("head", self.repo.main_sha()))
        self.assertEqual(self.repo.file_at(sealed["tip"], "P202.lean"), "fixed\n")
        member = next(m for m in self.controller.members(batch["id"]) if m["number"] == 202)
        self.assertEqual((member["provenance"], member["explanation"]), ("edited", "Fixed P202."))
        self.assertEqual(self.controller.store.row("tasks", {"id": preparation.task_id})["resolution"], "adopted")
        self.assertEqual(len(self.github.runs), 2, "the prepared result still needs the new head's CI")
        self.assertEqual(self.github.runs[-1].head_sha, sealed["tip"])

    def test_a_clean_preparation_release_unblocks_sealing(self):
        batch = self.open_batch()
        self.quiet()
        task = self.controller.claim_task("preparer", "admin-worker")
        self.land_head()
        self.assertIsNone(self.controller._head())
        self.controller.release_task(task.task_id, task.claim_token, "prepared_clean")
        self.controller.tick()
        self.assertEqual(self.controller._head()["id"], batch["id"])

    def test_a_worker_release_leaves_an_unclaimed_offer_that_can_seal(self):
        batch = self.open_batch()
        self.quiet()
        task = self.controller.claim_task("preparer", "admin-worker")
        self.land_head()
        self.controller.release_task(task.task_id, task.claim_token, "worker-stopped")
        self.controller.tick()
        self.assertEqual(self.controller._head()["id"], batch["id"])
        self.assertEqual(self.controller.store.row("tasks", {"id": task.task_id})["resolution"], "sealed")

    def test_an_expired_preparation_claim_unblocks_sealing_and_rejects_late_results(self):
        batch = self.open_batch()
        self.quiet()
        task = self.controller.claim_task("preparer", "admin-worker")
        self.land_head()
        self.assertIsNone(self.controller._head())
        self.clock.advance(self.controller.setting("claim_ttl_seconds") + 1)
        self.controller.tick()
        self.assertEqual(self.controller._head()["id"], batch["id"])
        result = self.controller.submit_task(task.task_id, task.claim_token, task.tip)
        self.assertEqual((result.accepted, result.reason), (False, "claim-expired"))

    def test_an_unclaimed_preparation_offer_does_not_delay_sealing(self):
        batch = self.open_batch()
        self.quiet()
        [task] = self.prepare_tasks()
        self.land_head()
        self.assertEqual(self.controller._head()["id"], batch["id"])
        self.assertEqual(self.controller.store.row("tasks", {"id": task["id"]})["resolution"], "sealed")

    def test_a_clean_release_records_the_version_and_a_failed_one_is_not_retried(self):
        batch = self.open_batch()
        self.quiet()
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.controller.release_task(task.task_id, task.claim_token, "prepared_clean")
        self.assertEqual(
            self.controller.store.row("batches", {"id": batch["id"]})["prepared_version"], batch["version"]
        )
        self.assertEqual(self.prepare_tasks("submitted")[0]["resolution"], "prepared")
        self.quiet()
        self.assertEqual(self.prepare_tasks(), [])
        self.approve(204, {"P204.lean": "204\n"})
        self.controller.tick()
        self.quiet()
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.controller.release_task(task.task_id, task.claim_token, "agent_failed", "no progress")
        self.assertEqual(self.prepare_tasks("superseded")[-1]["resolution"], "failed")
        self.quiet()
        self.assertEqual(self.prepare_tasks(), [], "not retried at the same version")
        # A release for want of artifacts leaves the task open for the next claim, as for the head.
        self.approve(205, {"P205.lean": "205\n"})
        self.controller.tick()
        self.quiet()
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.controller.release_task(task.task_id, task.claim_token, "artifacts_unavailable")
        self.assertEqual(len(self.prepare_tasks()), 1)
        self.assertEqual(self.controller.claim_task("worker-1", "admin-worker").task_id, task.task_id)

    def test_an_own_base_preparation_checkpoint_fails_it_and_a_rebased_head_does_not_take_it(self):
        batch = self.open_batch()
        self.quiet()
        agent = ScriptedAgent(
            "preparer",
            "admin-worker",
            self.repo,
            self.root / "preparer",
            lambda _: {f"{PROJECT}#202": Resolution({"P202.lean": "fixed\n"}, explanation="Fixed P202.")},
        )
        task = agent.claim(self.controller)
        self.assertEqual((task.kind, task.extra.get("can_checkpoint_repair")), ("prepare", True))
        tip = agent.produce(task)
        notes = json.dumps({"repair_checkpoint": [{"kind": "lint", "module": "TauCeti.P202", "message": "unused"}]})
        result = self.controller.submit_task(task.task_id, task.claim_token, tip, notes, checkpoint=True)
        self.assertEqual((result.accepted, result.reason), (False, "repair-checkpoint"))
        self.assertEqual(self.prepare_tasks("superseded")[-1]["resolution"], "failed")
        self.quiet()
        self.assertEqual(self.prepare_tasks(), [], "not retried at the same version")
        # The head lands, so the batch is rebased onto the new `main` when it seals: another chain.
        self.land_head()
        head = self.controller._head()
        self.assertEqual(head["id"], batch["id"])
        self.assertNotEqual(head["base"], task.onto)
        run = self.github.runs[-1]
        run.verdict, run.diagnostics = "fail", [{"kind": "compiler", "module": "P202.lean", "message": "boom"}]
        self.github.complete_runs()
        for context in VERDICT_CONTEXTS:
            self.controller.handle_event("status", {"sha": run.head_sha, "context": context})
        self.controller.tick()
        repair = self.controller.claim_task("repairer", "admin-worker")
        self.assertEqual((repair.kind, repair.batch_id), ("repair", batch["id"]))
        self.assertNotIn("repair_checkpoint", repair.extra, "the chain was built on another base")


class PreRebasedCase(ControllerCase):
    """A head waiting on CI and an open batch pre-rebased onto its tip, with the helpers the preparation
    of that pre-rebased chain is tested with."""

    def setUp(self):
        super().setUp()
        self.controller.set_setting("repair_concurrency", 2, "t")  # room for one background claim
        self.controller.set_setting("prepare_min_members", 2, "t")
        self.controller.set_setting("prepare_quiet_seconds", 0, "t")
        self.assertTrue(DEFAULT_SETTINGS["prepare_pre_rebased"], "on by default again (decision 174)")

    def open_batch(self):
        """A head waiting on CI and an open batch of 201 and 202, prepared on its own base and pre-rebased
        cleanly onto the head's tip."""
        self.controller.set_setting("pre_rebase_enabled", False, "t")
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        self.approve(201, {"P201.lean": "201\n"})
        self.approve(202, {"P202.lean": "202\n"})
        self.controller.tick()
        batch = self.controller.store.row("batches", {"state": "open"})
        own = self.controller.claim_task("worker-1", "admin-worker")
        self.assertEqual((own.kind, own.tip, own.base), ("prepare", batch["tip"], batch["base"]))
        self.assertNotIn("pre_rebased", own.extra, "the own-base preparation comes first")
        self.controller.release_task(own.task_id, own.claim_token, "prepared_clean")
        self.controller.set_setting("pre_rebase_enabled", True, "t")
        self.controller.tick()
        return self.controller.store.row("batches", {"id": batch["id"]})

    def head(self):
        return self.controller.store.row("batches", {"state": "head"})

    def row(self, batch):
        return self.controller.store.row("batches", {"id": batch["id"]})

    def verify_head(self):
        """The head's tip passed its own verification."""
        head = self.head()
        self.controller.store.update("batches", {"id": head["id"]}, verified_tip=head["tip"])

    def pre_rebased_tasks(self, state="open"):
        return [
            t
            for t in self.controller.store.rows("tasks", {"kind": "prepare", "state": state}, order="id")
            if t["pre_rebase_source"]
        ]

    def preparation(self):
        return self.controller.status()["open_batches"][0]["pre_rebase"]

    def land_head(self):
        self.github.complete_runs()
        for context in VERDICT_CONTEXTS:
            self.controller.handle_event("status", {"sha": self.github.runs[-1].head_sha, "context": context})
        self.controller.tick()  # observes the verdict and promotes
        self.controller.tick()  # seals the next head


class PreRebaseBeforeDispatch(PreRebasedCase):
    """A head whose tip passed its own verification lets the next batch be pre-rebased and prepared
    before its CI request is sent (decision 330)."""

    def watch_send(self, batch):
        """Patch `_ci` to record, at each send, the open pre-rebased preparations and whether the
        ref each one names is already on GitHub."""
        seen = []
        real = self.controller._ci

        def send(head, now):
            tasks = [t for t in self.pre_rebased_tasks() if t["batch_id"] == batch["id"]]
            published = []
            for task in tasks:
                ref = f"refs/tauceti-queue/batches/{batch['id']}/pre-rebased/{task['tip']}"
                try:
                    published.append(self.repo.rev_parse(ref) == task["tip"])
                except Exception:  # noqa: BLE001 - an unpublished ref
                    published.append(False)
            seen.append((head["id"], [t["onto"] for t in tasks], published, len(self.github.dispatches)))
            return real(head, now)

        return seen, mock.patch.object(self.controller, "_ci", side_effect=send)

    def test_a_verified_heads_successor_is_prepared_before_its_ci_request_is_sent(self):
        self.controller.set_setting("publication_enabled", False, "t")
        batch = self.open_batch()
        head = self.head()
        self.assertEqual(self.controller.store.rows("ci_attempts", {"batch_id": head["id"]}), [])
        self.assertEqual((self.row(batch)["pre_rebase_state"], self.pre_rebased_tasks()), ("", []))
        not_dispatched = f"head {head['id']} v{head['version']} is not dispatched"
        self.assertEqual(self.controller._pre_rebase_blocked(head), not_dispatched, "an unverified tip waits")
        self.verify_head()
        self.assertEqual(
            self.controller._pre_rebase_blocked(self.head()), not_dispatched, "nothing moves with publication off"
        )
        self.controller.set_setting("publication_enabled", True, "t")
        self.assertIsNone(self.controller._pre_rebase_blocked(self.head()))
        seen, patched = self.watch_send(batch)
        dispatches = len(self.github.dispatches)
        with patched:
            self.controller.tick()
        self.assertEqual(seen[0], (head["id"], [head["tip"]], [True], dispatches), "prepared and published first")
        self.assertEqual(len(self.github.dispatches), dispatches + 1, "and the head is sent in the same pass")
        claimed = self.controller.claim_task("worker-1", "admin-worker")
        self.assertEqual((claimed.kind, claimed.onto), ("prepare", head["tip"]))
        self.controller.tick()
        self.assertEqual(len(self.pre_rebased_tasks()), 1, "the later steps add nothing")

    def test_the_preparation_is_not_offered_before_its_ref_is_published(self):
        batch = self.open_batch()
        self.verify_head()
        self.controller.tick()
        [task] = self.pre_rebased_tasks()
        key = f"retain:refs/tauceti-queue/batches/{batch['id']}/pre-rebased/{task['tip']}:{task['tip']}"
        entry = self.controller.store.row("outbox", {"key": key})
        self.assertEqual(entry["state"], "done")
        self.controller.store.update("outbox", {"id": entry["id"]}, state="pending")
        self.assertIsNone(self.controller.claim_task("worker-1", "admin-worker"), "a pending push holds it back")
        self.controller.store.update("outbox", {"id": entry["id"]}, state="done")
        claimed = self.controller.claim_task("worker-1", "admin-worker")
        self.assertEqual((claimed.kind, claimed.task_id), ("prepare", task["id"]))

    def test_a_head_sealed_from_its_prepared_chain_has_its_successor_prepared_before_the_send(self):
        batch = self.open_batch()
        self.verify_head()
        self.controller.tick()
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.assertIn("pre_rebased", task.extra)
        self.controller.release_task(task.task_id, task.claim_token, "prepared_clean")
        self.approve(301, {"P301.lean": "301\n"})
        self.approve(302, {"P302.lean": "302\n"})
        self.controller.tick()
        behind = self.controller.store.row("batches", {"state": "open"}, order="id DESC")
        self.assertNotEqual(behind["id"], batch["id"])
        seen, patched = self.watch_send(behind)
        with patched:
            self.land_head()
        new_head = self.head()
        self.assertEqual((new_head["id"], new_head["verified_tip"]), (batch["id"], new_head["tip"]))
        sends = [entry for entry in seen if entry[0] == batch["id"]]
        self.assertTrue(sends, "the new head was sent")
        self.assertEqual(sends[0][1:3], ([new_head["tip"]], [True]), "its successor was prepared before the send")


class PreRebasedPreparation(PreRebasedCase):
    """A `prepare` task of the next batch's pre-rebased chain on the head's tip, so the head it seals as
    reaches CI with published outputs for its exact tip."""

    def setUp(self):
        super().setUp()
        # These cases are about the preparation itself: every head tip counts as having passed its own
        # verification until CI fails it on the source. `KnownGoodHeadTip` covers that rule.
        real = self.controller._head_tip_verified

        def verified(head):
            return real(dict(head, verified_tip=head["tip"]) if head is not None else None)

        patcher = mock.patch.object(self.controller, "_head_tip_verified", side_effect=verified)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_pre_rebased_preparation_warms_from_the_heads_tips_then_the_batchs_own(self):
        batch = self.open_batch()
        head = self.head()
        self.controller._record_tip(head["id"], head["version"] + 1, "1" * 40, self.clock())
        self.controller.store.update("batches", {"id": head["id"]}, version=head["version"] + 1, tip="1" * 40)
        self.controller._record_tip(head["id"], head["version"] + 2, head["tip"], self.clock())
        self.controller.store.update("batches", {"id": head["id"]}, version=head["version"] + 2, tip=head["tip"])
        own_tips = [
            row["tip"]
            for row in self.controller.store.rows("batch_tips", {"batch_id": batch["id"]}, order="version DESC")
        ]
        claimed = self.controller.claim_task("worker-1", "admin-worker")
        self.assertIn("pre_rebased", claimed.extra)
        self.assertEqual(claimed.warm_revs[0], head["tip"], "the head's tip, never its earlier ones (decision 202)")
        self.assertNotIn("1" * 40, claimed.warm_revs)
        self.assertEqual(claimed.warm_revs[1], batch["tip"], "then the batch tip the pre-rebase covers")
        self.assertEqual(claimed.warm_revs[2:], [t for t in own_tips if t != batch["tip"]][:4])
        self.assertEqual(len(claimed.warm_revs), len(set(claimed.warm_revs)))

    def test_adopting_the_pre_rebase_creates_a_prepare_task_for_the_pre_rebased_chain(self):
        batch = self.open_batch()
        head = self.head()
        [task] = self.pre_rebased_tasks()
        self.assertEqual(
            (task["batch_id"], task["base"], task["tip"], task["onto"], task["pre_rebase_source"]),
            (batch["id"], head["tip"], batch["pre_rebase_tip"], head["tip"], batch["tip"]),
            "the replayed commits on the head's tip, not the batch's own chain",
        )
        self.assertEqual(self.controller.status()["counters"]["tasks_prepare_pre_rebased"], 1)
        ref = f"refs/tauceti-queue/batches/{batch['id']}/pre-rebased/{batch['pre_rebase_tip']}"
        self.assertEqual(self.repo.rev_parse(ref), batch["pre_rebase_tip"], "published for the worker to fetch")
        status = self.preparation()
        self.assertEqual(
            (status["preparation"], status["prepare_task_id"], status["prepare_claimed"]),
            ("preparing", task["id"], False),
        )
        background = self.controller.status()["open_batches"][0]["background"]
        self.assertEqual(
            background["active"], {"kind": "prepare", "task_id": task["id"], "claimed": False, "chain": "pre_rebased"}
        )
        claimed = self.controller.claim_task("worker-1", "admin-worker")
        self.assertEqual((claimed.kind, claimed.task_id), ("prepare", task["id"]))
        self.assertEqual((claimed.base, claimed.tip, claimed.onto), (head["tip"], batch["pre_rebase_tip"], head["tip"]))
        self.assertEqual(
            claimed.extra["pre_rebased"],
            {
                "source": batch["tip"],
                "batch_base": batch["base"],
                "head_batch_id": head["id"],
                "head_base": head["base"],
            },
        )
        self.assertIn(ref, claimed.retained_refs)
        self.assertEqual(claimed.extra["renew_after"], 15)
        self.assertEqual([m.number for m in claimed.members], [201, 202])
        self.assertIsNone(self.controller.claim_task("worker-2", "admin-worker"), "the last slot is the head's")
        self.assertTrue(self.preparation()["prepare_claimed"])
        self.controller.tick()
        self.assertEqual(len(self.pre_rebased_tasks()), 1, "one background task per batch")

    def test_clean_pre_rebase_preparation_gets_compiled_cross_batch_collisions(self):
        from unittest.mock import patch

        fetching = patch.object(self.controller, "_fetch_declaration_names", return_value=False)
        fetching.start()
        self.addCleanup(fetching.stop)
        self.approve(101, {"A.lean": "def a := 1\n"})
        self.controller.tick()
        self.approve(201, {"P201.lean": "def b := 1\n"})
        self.approve(202, {"P202.lean": "def c := 1\n"})
        for row in self.controller.store.rows("inputs"):
            record = {
                "state": "known",
                "version": 1,
                "head": row["head_sha"],
                "base": self.repo.main_sha(),
                "tested": row["head_sha"],
                "complete": True,
                "added": {f"TauCeti.M{row['number']}": ["Generated.shared" if row["number"] != 202 else "other"]},
            }
            self.controller.store.update("inputs", {"id": row["id"]}, declaration_names=json.dumps(record))
        self.controller.tick()
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.assertIn("pre_rebased", task.extra)
        cross = next(d for d in task.diagnostics if d["kind"] == "cross_batch")
        [collision] = cross["added_by_both"]
        self.assertEqual(collision["name"], "Generated.shared")
        self.assertEqual([m["pr"] for m in collision["head"]], [101])
        self.assertEqual([m["pr"] for m in collision["next"]], [201])

    def test_no_task_before_the_own_base_preparation_or_below_the_size(self):
        self.controller.set_setting("prepare_min_members", 3, "t")
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        self.approve(201, {"P201.lean": "201\n"})
        self.approve(202, {"P202.lean": "202\n"})
        self.controller.tick()
        self.assertEqual(self.pre_rebased_tasks(), [])
        self.assertEqual(
            (self.preparation()["preparation"], self.preparation()["prepare_blocked"]),
            ("unprepared", "below prepare_min_members"),
        )
        self.controller.set_setting("prepare_pre_rebased", False, "t")
        self.controller.set_setting("prepare_min_members", 2, "t")
        self.controller.tick()
        self.assertEqual(self.pre_rebased_tasks(), [])
        self.controller.set_setting("prepare_pre_rebased", True, "t")
        self.controller.tick()
        self.assertEqual(len(self.pre_rebased_tasks()), 1)

    def test_the_adopted_result_becomes_the_pre_rebase_and_seals_with_its_exact_tip(self):
        batch = self.open_batch()
        agent = ScriptedAgent(
            "preparer",
            "admin-worker",
            self.repo,
            self.root / "preparer",
            lambda task: {
                f"{PROJECT}#202": Resolution({"P202.lean": "fixed on the head\n"}, explanation="Fixed P202.")
            },
        )
        task = agent.claim(self.controller)
        self.assertIn("pre_rebased", task.extra)
        row = self.controller.store.row("tasks", {"id": task.task_id})
        diagnostics = loads(row["diagnostics"], [])
        diagnostics.append(
            {
                "kind": "admission_predictions",
                "records": [{"kind": "declaration_collision", "name": "Generated.shared", "sources": [{"pr": 202}]}],
            }
        )
        self.controller.store.update("tasks", {"id": task.task_id}, diagnostics=json.dumps(diagnostics))
        tip = agent.produce(task)
        result = self.controller.submit_task(task.task_id, task.claim_token, tip, worker_notes="{}")
        self.assertTrue(result.accepted, result)
        event = self.controller.store.row("journal", {"kind": "admission-repair-result"}, order="id DESC")
        detail = loads(event["detail"])
        self.assertEqual(detail["task_id"], task.task_id)
        self.assertIsNone(detail["attempt_id"], "a background result must not bind to the preceding head's CI")
        self.assertEqual(detail["edited"], [f"{PROJECT}#202"])
        self.assertEqual(result.provenance, {f"{PROJECT}#201": "clean", f"{PROJECT}#202": "edited"})
        after = self.controller.store.row("batches", {"id": batch["id"]})
        self.assertEqual(
            (after["version"], after["base"], after["tip"]),
            (batch["version"], batch["base"], batch["tip"]),
            "the batch's own chain is unchanged",
        )
        self.assertEqual(
            (after["pre_rebase_state"], after["pre_rebase_tip"], after["pre_rebase_prepared"]),
            ("adopted", tip, tip),
        )
        self.assertEqual(after["pre_rebase_onto"], self.head()["tip"])
        self.assertEqual(loads(after["pre_rebase_edits"])[f"{PROJECT}#202"]["explanation"], "Fixed P202.")
        status = self.preparation()
        self.assertEqual((status["preparation"], status["prepared_tip"]), ("prepared", tip))
        self.assertEqual(self.controller.status()["counters"]["pre_rebased_prepares_adopted"], 1)
        self.controller.tick()
        self.assertEqual(self.pre_rebased_tasks(), [], "prepared for this head tip: nothing more to do")
        self.land_head()
        sealed = self.controller.store.row("batches", {"id": batch["id"]})
        self.assertEqual(sealed["state"], "head")
        self.assertEqual(sealed["tip"], tip, "the head CI runs on is exactly the prepared tip")
        members = {m["number"]: m for m in self.controller.members(batch["id"])}
        self.assertEqual((members[202]["provenance"], members[201]["provenance"]), ("edited", "clean"))
        self.assertIn("Fixed P202.", members[202]["explanation"])
        self.assertEqual(self.github.runs[-1].head_sha, tip)

    def test_a_member_the_prepare_removed_under_the_module_time_limit_is_withdrawn_at_the_seal(self):
        """Decision 395 B: the seal that adopts a prepared pre-rebased chain withdraws the member its prepare
        emptied under the module-time limit, as adoption withdraws one a repair emptied."""
        from tauceti_queue import module_times

        batch = self.open_batch()
        note = module_times.MARKER + " `TauCeti.P202` took 900 s; a new module may take at most 300 s."
        agent = ScriptedAgent(
            "preparer",
            "admin-worker",
            self.repo,
            self.root / "preparer",
            lambda task: {f"{PROJECT}#202": Resolution(empty=True, explanation=note)},
        )
        task = agent.claim(self.controller)
        tip = agent.produce(task)
        result = self.controller.submit_task(task.task_id, task.claim_token, tip, worker_notes="{}")
        self.assertTrue(result.accepted, result)
        self.land_head()
        members = {m["number"]: m for m in self.controller.members(batch["id"])}
        self.assertEqual(members[202]["withdrawn"], 1)
        row = self.controller.input_for(PROJECT, 202)
        self.assertEqual((row["state"], row["reason"]), ("cancelled", "empty-commit"))
        self.assertEqual(members[201]["withdrawn"], 0)
        [entry] = self.controller.store.journal_entries("member-withdrawn-empty")
        self.assertEqual(entry["detail"]["number"], 202)

    def main_moves_after_preparation(self, prepare):
        """Batch 1525 (5 December): its pre-rebased chain was prepared and published on the head's tip,
        the head landed, then `main` moved again before the seal. The seal replayed the prepared chain
        onto the new `main`, and the prepared tip, a nearly identical tree, was named neither to staging
        nor to the head's repair task, so staging rebuilt the batch's whole closure. `prepare(batch,
        pool)` prepares the chain with a clean pool and returns the prepared tip."""
        batch = self.open_batch()
        pool = {"scope": "batch", "batch_id": str(batch["id"]), "seeds": []}
        prepared = prepare(batch, pool)
        self.assertEqual(self.row(batch)["pre_rebase_prepared"], prepared)
        self.assertIsNotNone(self.controller.store.row("output_provenance", {"tip": prepared}))
        # The head lands, then `main` moves (a direct commit) before the batch behind it seals.
        self.github.complete_runs()
        for context in VERDICT_CONTEXTS:
            self.controller.handle_event("status", {"sha": self.github.runs[-1].head_sha, "context": context})
        self.controller.tick()  # observes the verdict and promotes
        moved = self.repo.advance_main({"docbuild/Z.txt": "z\n"})
        self.controller.tick()  # seals the batch behind it onto the moved `main`
        self.controller.tick()
        head = self.head()
        self.assertEqual(head["id"], batch["id"])
        self.assertEqual(head["base"], moved)
        self.assertNotEqual(head["tip"], prepared, "replayed onto the moved main")
        recorded = {row["tip"] for row in self.controller.store.rows("batch_tips", {"batch_id": batch["id"]})}
        self.assertNotIn(prepared, recorded, "the prepared tip is never one of the batch's tips")
        self.assertEqual(self.github.runs[-1].head_sha, head["tip"])
        revs = self.github.dispatches[-1]["client_payload"]["repair_outputs_revs"]
        self.assertIn(prepared, revs, "staging may restore the prepared tip's published outputs")
        self.assertLess(revs.index(prepared), revs.index(head["base"]))
        self.assertEqual(self.controller._repair_outputs_revs(head), revs)
        # The head's repair task warms from it too, and a pool seeded with it keeps its clean provenance.
        repair = {"kind": "repair", "tip": head["tip"], "onto": head["base"], "base": head["base"]}
        self.assertIn(prepared, self.controller._warm_revs(repair, head))
        seeded = {
            "scope": "batch",
            "batch_id": str(batch["id"]),
            "seeds": [{"revision": prepared, "packages": "seed"}],
        }
        self.assertIsNone(self.controller._pool_problem(seeded, head["tip"], batch["id"]))
        self.assertIsNotNone(
            self.controller._pool_problem(dict(seeded, batch_id=str(batch["id"] + 1)), head["tip"], batch["id"] + 1),
            "never another batch's",
        )

    def test_main_moving_after_an_adopted_preparation_still_offers_its_outputs(self):
        def submit(batch, pool):
            agent = ScriptedAgent(
                "preparer",
                "admin-worker",
                self.repo,
                self.root / "preparer",
                lambda task: {
                    f"{PROJECT}#202": Resolution({"P202.lean": "fixed on the head\n"}, explanation="Fixed P202.")
                },
            )
            task = agent.claim(self.controller)
            self.assertIn("pre_rebased", task.extra)
            prepared = agent.produce(task)
            notes = json.dumps({"artifact_pool": pool})
            result = self.controller.submit_task(task.task_id, task.claim_token, prepared, worker_notes=notes)
            self.assertTrue(result.accepted, result)
            return prepared

        self.main_moves_after_preparation(submit)

    def test_main_moving_after_a_clean_preparation_still_offers_its_outputs(self):
        def release(batch, pool):
            task = self.controller.claim_task("worker-1", "admin-worker")
            self.assertIn("pre_rebased", task.extra)
            self.controller.release_task(
                task.task_id, task.claim_token, "prepared_clean", notes={"artifact_pool": pool}
            )
            return task.tip

        self.main_moves_after_preparation(release)

    def test_only_preparations_on_code_that_lands_with_the_tip_are_offered(self):
        batch = self.open_batch()
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.assertIn("pre_rebased", task.extra)
        self.controller.release_task(task.task_id, task.claim_token, "prepared_clean")
        pool = {"scope": "batch", "batch_id": str(batch["id"]), "seeds": []}
        clone, main = self.repo.clone, self.repo.main_sha()

        def commit(parent, message):
            return run_git(clone, "commit-tree", f"{parent}^{{tree}}", "-p", parent, "-m", message).strip()

        def published(onto, message):
            prepared = commit(onto, message)
            self.controller.store.journal(
                self.clock(), "pre-rebase-prepared", batch["id"], task_id=task.task_id, onto=onto, tip=prepared
            )
            self.controller._record_provenance({"artifact_pool": pool}, prepared, batch["id"], self.clock())
            return prepared

        # A preparation onto a head tip that never lands (neither an ancestor of the batch's tip nor
        # a landed batch's tip): its outputs may hold the head's members, which never land with this
        # batch (decision 202).
        unlanded = commit(main, "a head tip that never lands")
        refused = published(unlanded, "prepared on it")
        current = self.row(batch)
        self.assertFalse(chain.is_ancestor(clone, unlanded, current["tip"]))
        self.assertEqual(self.controller._prepared_tips(current, current["tip"]), [])
        self.assertNotIn(refused, self.controller._repair_outputs_revs(current))
        seeded = {"scope": "batch", "batch_id": str(batch["id"]), "seeds": [{"revision": refused, "packages": "seed"}]}
        self.assertIn("do not land", self.controller._pool_problem(seeded, current["tip"], batch["id"]) or "")
        # Without this batch's clean provenance, never.
        ancestor = published(current["base"], "prepared on an ancestor")
        self.controller.store.execute(
            "UPDATE output_provenance SET batch_id = ? WHERE tip = ?", (batch["id"] + 1, ancestor)
        )
        self.assertEqual(self.controller._prepared_tips(current, current["tip"]), [])
        # On a landed batch's final tip, even one that is not an ancestor: offered, and a clean seed.
        landed = self.controller.store.row("batches", {"state": "head"})
        self.controller.store.update("batches", {"id": landed["id"]}, state="landed", tip=unlanded)
        self.assertEqual(self.controller._prepared_tips(current, current["tip"]), [refused])
        self.assertIsNone(self.controller._pool_problem(seeded, current["tip"], batch["id"]))

    def test_a_clean_preparation_journaled_without_onto_takes_its_tasks(self):
        """`prepared` entries written before they named `onto` take it from their task; none without one."""
        batch = self.open_batch()
        task = self.controller.claim_task("worker-1", "admin-worker")
        pool = {"scope": "batch", "batch_id": str(batch["id"]), "seeds": []}
        self.controller.release_task(task.task_id, task.claim_token, "prepared_clean", notes={"artifact_pool": pool})
        [entry] = [
            e for e in self.controller.store.journal_entries("prepared", batch["id"]) if e["detail"].get("pre_rebased")
        ]
        self.assertEqual(entry["detail"]["onto"], task.onto)
        legacy = {k: v for k, v in entry["detail"].items() if k != "onto"}
        self.controller.store.update("journal", {"id": entry["id"]}, detail=json.dumps(legacy))
        self.assertEqual(self.controller._prepared_tips(self.row(batch), task.onto), [task.tip])
        self.controller.store.update(
            "journal", {"id": entry["id"]}, detail=json.dumps(dict(legacy, task_id=task.task_id + 1000))
        )
        self.assertEqual(self.controller._prepared_tips(self.row(batch), task.onto), [], "no task: not listed")

    def test_prepared_tips_check_each_onto_once_and_landed_seeds_need_no_git(self):
        batch = self.open_batch()
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.controller.release_task(task.task_id, task.claim_token, "prepared_clean")
        pool = {"scope": "batch", "batch_id": str(batch["id"]), "seeds": []}
        onto = "e" * 40
        for n in range(20):
            prepared = f"{n:040x}"
            self.controller.store.journal(
                self.clock(), "pre-rebase-prepared", batch["id"], task_id=task.task_id, onto=onto, tip=prepared
            )
            self.controller._record_provenance({"artifact_pool": pool}, prepared, batch["id"], self.clock())
        current = self.row(batch)
        real = chain._git
        calls = []

        def counted(repo, *args, **kwargs):
            calls.append(args)
            return real(repo, *args, **kwargs)

        with mock.patch.object(chain, "_git", side_effect=counted):
            self.assertEqual(self.controller._prepared_tips(current, current["tip"]), [])
            self.assertEqual(len(calls), 1, "one ancestry check for the one distinct onto")
            calls.clear()
            landed = self.controller.store.row("batches", {"state": "head"})
            self.controller.store.update("batches", {"id": landed["id"]}, state="landed")
            self.controller.store.execute(
                "INSERT OR IGNORE INTO output_provenance (tip, batch_id, recorded_at) VALUES (?, ?, ?)",
                (landed["tip"], landed["id"], self.clock()),
            )
            seeds = [{"revision": landed["tip"], "packages": "seed"}] * 4
            self.assertIsNone(
                self.controller._pool_problem(
                    {"scope": "batch", "batch_id": str(batch["id"]), "seeds": seeds}, current["tip"], batch["id"]
                )
            )
            self.assertEqual(calls, [], "a landed batch's tip is accepted before any preparation is examined")
            # One preparation among many on other ontos: checking it as a seed examines only its own.
            for n in range(5):
                other = f"{n + 1:x}" * 40
                self.controller.store.journal(
                    self.clock(),
                    "pre-rebase-prepared",
                    batch["id"],
                    task_id=task.task_id,
                    onto=other,
                    tip=f"{n + 100:040x}",
                )
                self.controller._record_provenance(
                    {"artifact_pool": pool}, f"{n + 100:040x}", batch["id"], self.clock()
                )
            calls.clear()
            self.assertEqual(self.controller._prepared_tips(current, current["tip"], only=f"{3:040x}"), [])
            self.assertEqual(len(calls), 1, "only the seed's own preparation is checked")

    def test_a_clean_release_marks_the_chain_prepared_and_a_failure_is_not_retried(self):
        batch = self.open_batch()
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.assertIn("pre_rebased", task.extra)
        self.controller.release_task(task.task_id, task.claim_token, "prepared_clean")
        after = self.controller.store.row("batches", {"id": batch["id"]})
        self.assertEqual(after["pre_rebase_prepared"], batch["pre_rebase_tip"])
        self.assertEqual(self.pre_rebased_tasks("submitted")[0]["resolution"], "prepared")
        self.controller.tick()
        self.assertEqual(self.pre_rebased_tasks(), [])
        self.assertEqual(self.preparation()["preparation"], "prepared")
        self.land_head()
        self.assertEqual(self.controller.store.row("batches", {"id": batch["id"]})["tip"], batch["pre_rebase_tip"])

    def test_a_failed_preparation_is_not_retried_for_the_same_chain(self):
        self.open_batch()
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.controller.release_task(task.task_id, task.claim_token, "agent_failed", "no progress")
        self.assertEqual(self.pre_rebased_tasks("superseded")[0]["resolution"], "failed")
        self.controller.tick()
        self.assertEqual(self.pre_rebased_tasks(), [])
        status = self.preparation()
        self.assertEqual(status["preparation"], "unprepared")
        self.assertEqual(status["prepare_blocked"], f"prepare task {task.task_id} was failed")

    def test_superseded_when_the_heads_tip_changes(self):
        self.open_batch()
        head = self.head()
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.assertIn("pre_rebased", task.extra)
        # Main moves: the head is replayed onto it, so its tip (the chain's base) changes.
        self.repo.advance_main({"Z.lean": "z\n"})
        self.controller.tick()
        self.assertNotEqual(self.head()["tip"], head["tip"])
        [superseded] = self.pre_rebased_tasks("superseded")
        self.assertEqual((superseded["id"], superseded["resolution"]), (task.task_id, "head-moved"))
        with self.assertRaises(TaskError):
            self.controller.renew_task(task.task_id, task.claim_token)
        result = self.controller.submit_task(task.task_id, task.claim_token, task.tip)
        self.assertEqual((result.accepted, result.reason), (False, "claim-superseded"))

    def test_sealing_waits_for_and_adopts_a_running_pre_rebased_preparation(self):
        batch = self.open_batch()
        agent = ScriptedAgent(
            "preparer",
            "admin-worker",
            self.repo,
            self.root / "preparer",
            lambda _: {f"{PROJECT}#202": Resolution({"P202.lean": "fixed on the head\n"}, explanation="Fixed P202.")},
        )
        task = agent.claim(self.controller)
        self.assertIn("pre_rebased", task.extra)
        tip = agent.produce(task)
        self.land_head()
        self.assertIsNone(self.head())
        self.controller.renew_task(task.task_id, task.claim_token)
        self.assertIsNone(self.controller.claim_task("second-worker", "admin-worker"))
        result = self.controller.submit_task(task.task_id, task.claim_token, tip)
        self.assertTrue(result.accepted, result)
        self.controller.tick()
        sealed = self.controller.store.row("batches", {"id": batch["id"]})
        self.assertEqual((sealed["state"], sealed["tip"]), ("head", tip))
        self.assertEqual(self.repo.file_at(tip, "P202.lean"), "fixed on the head\n")
        self.assertEqual(self.controller.store.row("tasks", {"id": task.task_id})["resolution"], "adopted")
        self.assertEqual(self.github.runs[-1].head_sha, tip)


class PreparationHandoff(PreRebasedCase):
    """A preparation whose last round built the chain and left only audit or lint findings retains that
    chain as a checkpoint and fails; the head's repair task starts from it with those findings when it
    starts from the very chain the preparation started from (batch 1858: repair 2860 redid prepare
    2858's fixes for about 3 h 50 min)."""

    def setUp(self):
        super().setUp()
        real = self.controller._head_tip_verified

        def verified(head):
            return real(dict(head, verified_tip=head["tip"]) if head is not None else None)

        patcher = mock.patch.object(self.controller, "_head_tip_verified", side_effect=verified)
        self.verified, self.real_verified = patcher.start(), real
        self.addCleanup(patcher.stop)

    FINDINGS = [{"kind": "lint", "module": "TauCeti.P202", "message": f"simpNF: lemma_{i}"} for i in range(20)]

    def failed_preparation(self):
        """The pre-rebased chain's preparation fixes P202 and checkpoints on lint findings it never saw."""
        batch = self.open_batch()
        agent = ScriptedAgent(
            "preparer",
            "admin-worker",
            self.repo,
            self.root / "preparer",
            lambda _: {f"{PROJECT}#202": Resolution({"P202.lean": "fixed on the head\n"}, explanation="Fixed P202.")},
        )
        task = agent.claim(self.controller)
        self.assertEqual((task.kind, task.extra.get("can_checkpoint_repair")), ("prepare", True))
        self.assertIn("pre_rebased", task.extra)
        tip = agent.produce(task)
        notes = {
            "repair_checkpoint": self.FINDINGS,
            "repair_checkpoint_omitted": {"count": 1, "logs": ["lint-env.log"]},
        }
        result = self.controller.submit_task(task.task_id, task.claim_token, tip, json.dumps(notes), checkpoint=True)
        self.assertEqual((result.accepted, result.reason), (False, "repair-checkpoint"))
        return batch, task, tip

    def fail_head_ci(self):
        run = self.github.runs[-1]
        run.verdict = "fail"
        run.diagnostics = [{"kind": "compiler", "module": "P202.lean", "message": "P202.lean:1:0: error: boom"}]
        self.github.complete_runs()
        for context in VERDICT_CONTEXTS:
            self.controller.handle_event("status", {"sha": run.head_sha, "context": context})
        self.controller.tick()

    def repair_claim(self):
        task = self.controller.claim_task("repairer", "admin-worker")
        self.assertIsNotNone(task)
        self.assertEqual((task.kind, task.batch_id), ("repair", self.head()["id"]))
        return task

    def test_a_failed_preparation_hands_its_chain_and_findings_to_the_heads_repair(self):
        batch, prepare, tip = self.failed_preparation()
        row = self.controller.store.row("tasks", {"id": prepare.task_id})
        self.assertEqual((row["state"], row["resolution"]), ("superseded", "failed"))
        claim = self.controller.store.row("claims", {"task_id": prepare.task_id})
        self.assertEqual(claim["release_reason"], "repair-checkpoint")
        [failed] = self.controller.store.journal_entries("prepare-failed", batch["id"])
        self.assertEqual(failed["detail"]["reason"], "agent_failed")
        self.assertEqual(self.controller.status()["counters"]["prepare_handoffs_retained"], 1)
        self.assertEqual(self.controller._repair_stalls(), {}, "a preparation's checkpoint is no stall evidence")
        self.controller.tick()
        self.assertEqual(self.pre_rebased_tasks(), [], "not retried for the same chain")
        self.land_head()
        head = self.head()
        self.assertEqual(
            (head["id"], head["tip"]), (batch["id"], batch["pre_rebase_tip"]), "CI runs the unrepaired tip"
        )
        self.fail_head_ci()
        task = self.repair_claim()
        self.assertEqual(
            task.extra["repair_checkpoint"],
            {
                "tip": tip,
                "diagnostics": self.FINDINGS,
                "task_id": prepare.task_id,
                "omitted": 1,
                "logs": ["lint-env.log"],
            },
        )
        self.assertIn(f"refs/tauceti-queue/batches/{batch['id']}/submissions/{tip}", task.retained_refs)
        self.assertEqual(task.warm_revs[0], tip)
        # The retained chain is a valid result of the repair task as it stands.
        result = self.controller.submit_task(task.task_id, task.claim_token, tip)
        self.assertTrue(result.accepted, result)
        self.assertEqual(self.head()["tip"], tip)

    def test_the_heads_parallel_check_starts_from_the_handed_on_chain(self):
        """Production runs `parallel_check_enabled`: the check created when the unrepaired tip is
        dispatched (batch 1858's task 2860) is the head's repair task, and gets the handoff."""
        self.controller.set_setting("parallel_check_enabled", True, "t")
        batch, prepare, tip = self.failed_preparation()
        self.land_head()
        self.verified.side_effect = self.real_verified  # the sealed head's tip was never verified
        self.controller.tick()
        task = self.repair_claim()
        self.assertTrue(next(d for d in task.diagnostics if d["kind"] == "parallel_check")["proactive"])
        self.assertEqual(
            (task.extra["repair_checkpoint"]["tip"], task.extra["repair_checkpoint"]["task_id"]), (tip, prepare.task_id)
        )
        result = self.controller.submit_task(task.task_id, task.claim_token, tip)
        self.assertTrue(result.accepted, result)
        self.assertEqual(self.head()["tip"], tip)

    def test_a_scope_source_candidate_ci_would_refuse_is_not_handed_on(self):
        batch, _, tip = self.failed_preparation()
        self.land_head()
        self.fail_head_ci()
        head = self.head()
        row = self.controller.store.row("tasks", {"batch_id": head["id"], "kind": "repair", "state": "open"})
        self.assertEqual(self.controller._prepare_handoff(row, head)["tip"], tip)
        with (
            mock.patch.object(self.controller, "mixed", types.SimpleNamespace(mode="admit")),
            mock.patch.object(self.controller, "_candidate_coordinator", return_value=object()),
            mock.patch.object(self.controller, "_batch_grants", return_value={}),
            mock.patch.object(self.controller, "_scope_supported", return_value=False) as scope,
        ):
            self.assertIsNone(self.controller._prepare_handoff(row, head))
        scope.assert_called_once_with(row["onto"], tip, {})

    def test_the_repairs_own_checkpoint_replaces_the_handed_on_one(self):
        _, prepare, tip = self.failed_preparation()
        self.land_head()
        self.fail_head_ci()
        task = self.repair_claim()
        own = [{"kind": "audit", "module": "TauCeti.P202", "message": "duplicate declaration"}]
        result = self.controller.submit_task(
            task.task_id, task.claim_token, tip, json.dumps({"repair_checkpoint": own}), checkpoint=True
        )
        self.assertEqual(result.reason, "repair-checkpoint")
        again = self.repair_claim()
        self.assertEqual(again.extra["repair_checkpoint"], {"tip": tip, "diagnostics": own, "task_id": task.task_id})

    def test_a_member_leaving_since_the_preparation_drops_the_handoff(self):
        batch, _, tip = self.failed_preparation()
        self.land_head()
        self.fail_head_ci()
        self.assertTrue(self.controller.eject_from_head(PROJECT, 201, "kim")["ejected"])
        for _ in range(3):
            self.controller.tick()
        head = self.head()
        self.assertEqual([m["number"] for m in self.controller.members(head["id"])], [202])
        self.fail_head_ci()
        task = self.repair_claim()
        self.assertNotIn("repair_checkpoint", task.extra, "the repair starts from another chain")
        self.assertTrue(task.extra["can_checkpoint_repair"])
        self.assertNotIn(f"refs/tauceti-queue/batches/{batch['id']}/submissions/{tip}", task.retained_refs)

    def test_main_moving_under_the_head_drops_the_handoff(self):
        batch, _, _ = self.failed_preparation()
        self.repo.advance_main({"Z.lean": "z\n"})
        self.controller.tick()
        self.land_head()
        head = self.head()
        self.assertEqual(head["id"], batch["id"])
        self.fail_head_ci()
        task = self.repair_claim()
        self.assertNotIn("repair_checkpoint", task.extra, "the chain was built on another base")

    def test_a_chain_the_repair_task_could_not_submit_is_not_handed_on(self):
        batch, _, _ = self.failed_preparation()
        self.land_head()
        self.fail_head_ci()
        # P202 opts out of repair after the preparation edited it: the retained chain edits it, so the
        # repair task could not checkpoint or submit it.
        member = self.controller.store.row("members", {"batch_id": batch["id"], "number": 202})
        self.controller.store.update("members", {"id": member["id"]}, no_repair=1)
        task = self.repair_claim()
        self.assertNotIn("repair_checkpoint", task.extra)


class KnownGoodHeadTip(PreRebasedCase):
    """Decision 174: the next batch is verified and repaired only on a head tip that has passed its own
    verification, and that work is discarded, not carried, once the head fails CI or its tip moves."""

    def fail_head(self):
        """The head's running CI round fails on the source."""
        run = self.github.runs[-1]
        self.assertEqual(run.head_sha, self.head()["tip"])
        run.verdict, run.diagnostics = "fail", [{"kind": "compiler", "module": "A.lean", "message": "boom"}]
        self.github.complete_runs()
        self.controller.handle_event("status", {"sha": run.head_sha, "context": "build"})
        self.controller.tick()
        self.assertEqual(self.controller._current_attempt(self.head())["outcome"], "source-failure")

    def agent(self, name, member, content, *, verified=True):
        return ScriptedAgent(
            name,
            "admin-worker",
            self.repo,
            self.root / name,
            lambda _: {f"{PROJECT}#{member}": Resolution({f"{content[0]}": content[1]}, explanation="Fixed.")},
            verified=verified,
        )

    def test_known_good_means_a_workers_pass_on_the_exact_tip_that_ci_has_not_failed(self):
        self.open_batch()
        head = self.head()
        known_good = self.controller._head_tip_verified
        self.assertFalse(known_good(None))
        self.assertFalse(known_good(head), "dispatched, but no worker built this tip")
        self.assertFalse(known_good(dict(head, verified_tip="0" * 40)), "a pass on another tip does not count")
        self.assertTrue(known_good(dict(head, verified_tip=head["tip"])))
        attempt = self.controller._current_attempt(head)
        self.controller.store.update("ci_attempts", {"id": attempt["id"]}, outcome="source-failure")
        self.assertFalse(known_good(dict(head, verified_tip=head["tip"])), "CI failed it since")
        self.controller.store.update("ci_attempts", {"id": attempt["id"]}, outcome="pass")
        self.assertTrue(known_good(dict(head, verified_tip=head["tip"])))
        self.assertFalse(known_good(head), "a CI pass alone does not qualify: the head is about to land")

    def test_no_preparation_on_a_head_tip_without_its_own_verification(self):
        batch = self.open_batch()
        head = self.head()
        self.assertEqual((batch["pre_rebase_state"], batch["pre_rebase_onto"]), ("clean", head["tip"]))
        self.assertEqual(self.pre_rebased_tasks(), [], "the conflicts-only pre-rebase still runs, nothing more")
        self.assertEqual(
            self.preparation()["prepare_blocked"],
            f"head {head['id']}'s tip {head['tip'][:12]} has not passed its own verification",
        )
        self.verify_head()
        self.controller.tick()
        [task] = self.pre_rebased_tasks()
        self.assertEqual(task["onto"], head["tip"])

    def test_no_preparation_starts_once_the_heads_ci_has_passed(self):
        """A preparation started in the landing window would be preserved across the landing, and the seal
        would wait for it with staging idle: once the head's CI has passed, none starts."""
        batch = self.open_batch()
        self.verify_head()
        head = self.head()
        attempt = self.controller._current_attempt(head)
        self.controller.store.update("ci_attempts", {"id": attempt["id"]}, outcome="pass")
        self.assertEqual(
            self.controller._pre_rebased_prepare_blocked(self.row(batch)), f"head {head['id']} passed CI and is landing"
        )
        self.controller._prepare_pre_rebased(self.clock())
        self.assertEqual(self.pre_rebased_tasks(), [])
        self.controller.store.update("ci_attempts", {"id": attempt["id"]}, outcome="pending")
        self.controller.tick()
        self.assertEqual(len(self.pre_rebased_tasks()), 1, "while CI runs, the known-good tip is prepared on")

    def test_an_offer_made_while_ci_ran_is_not_claimed_once_it_passed(self):
        self.open_batch()
        self.verify_head()
        self.controller.tick()
        [offer] = self.pre_rebased_tasks()
        attempt = self.controller._current_attempt(self.head())
        self.controller.store.update("ci_attempts", {"id": attempt["id"]}, outcome="pass")
        self.assertIsNone(
            self.controller.claim_task("worker-1", "admin-worker"), "not newly claimed in the landing window"
        )
        self.controller.store.update("ci_attempts", {"id": attempt["id"]}, outcome="infrastructure")
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.assertEqual(task.task_id, offer["id"], "an infrastructure outcome keeps it eligible")
        self.controller.store.update("ci_attempts", {"id": attempt["id"]}, outcome="pass")
        self.controller.renew_task(task.task_id, task.claim_token)  # an owner already holding it finishes

    def test_a_head_repair_qualifies_its_tip_only_when_the_worker_verified_it(self):
        batch = self.open_batch()
        for attempt, verified in ((1, False), (2, True)):
            self.fail_head()
            repair = self.agent(f"repairer-{attempt}", 101, ("A.lean", f"fixed {attempt}\n"), verified=verified)
            result = repair.run(self.controller)
            self.assertEqual(repair.tasks[0].kind, "repair")
            self.assertTrue(result.accepted, result)
            self.controller.tick()
            self.controller.tick()
            head = self.head()
            self.assertEqual(head["verified_tip"], head["tip"] if verified else None)
            self.assertEqual(self.row(batch)["pre_rebase_onto"], head["tip"], "pre-rebased onto the new tip")
            self.assertEqual(len(self.pre_rebased_tasks()), int(verified))

    def test_a_head_that_fails_ci_discards_the_repairs_made_on_its_tip(self):
        batch = self.open_batch()
        self.verify_head()
        self.controller.tick()
        failed_tip = self.head()["tip"]
        preparer = self.agent("preparer", 202, ("P202.lean", "fixed on the head\n"))
        result = preparer.run(self.controller)
        self.assertIn("pre_rebased", preparer.tasks[0].extra)
        self.assertTrue(result.accepted, result)
        prepared = self.row(batch)
        self.assertEqual(
            (prepared["pre_rebase_state"], prepared["pre_rebase_prepared"], prepared["pre_rebase_verified"]),
            ("adopted", result.tip, result.tip),
        )
        self.fail_head()
        discarded = self.row(batch)
        self.assertEqual((discarded["pre_rebase_state"], discarded["pre_rebase_tip"]), ("", None))
        self.assertEqual(loads(discarded["pre_rebase_edits"], {}), {})
        [entry] = self.controller.store.journal_entries("pre-rebase-discarded")
        self.assertEqual((entry["detail"]["reason"], entry["detail"]["onto"]), ("head-failed", failed_tip))
        # The head's repair moves its tip: the batch is replayed afresh, without the discarded edit, and
        # prepared again once the new tip has passed its own verification.
        repair = self.agent("repairer", 101, ("A.lean", "fixed\n"))
        self.assertTrue(repair.run(self.controller).accepted)
        self.controller.tick()
        self.controller.tick()
        head = self.head()
        replayed = self.row(batch)
        self.assertEqual((replayed["pre_rebase_state"], replayed["pre_rebase_onto"]), ("clean", head["tip"]))
        self.assertEqual(chain.git(self.controller.clone, "show", f"{replayed['pre_rebase_tip']}:P202.lean"), "202\n")
        [again] = self.pre_rebased_tasks()
        self.assertEqual((again["onto"], again["tip"]), (head["tip"], replayed["pre_rebase_tip"]))

    def test_a_conflicts_only_pre_rebase_is_kept_when_the_head_fails(self):
        batch = self.open_batch()
        before = self.row(batch)
        self.fail_head()
        self.assertEqual(self.row(batch)["pre_rebase_tip"], before["pre_rebase_tip"], "nothing verified to discard")
        self.assertEqual(self.controller.store.journal_entries("pre-rebase-discarded"), [])

    def test_a_claimed_preparation_is_taken_back_when_the_head_fails_ci(self):
        self.open_batch()
        self.verify_head()
        self.controller.tick()
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.assertIn("pre_rebased", task.extra)
        self.fail_head()
        [superseded] = self.pre_rebased_tasks("superseded")
        self.assertEqual((superseded["id"], superseded["resolution"]), (task.task_id, "head-unverified"))
        result = self.controller.submit_task(task.task_id, task.claim_token, task.tip)
        self.assertFalse(result.accepted, result)

    def test_a_clean_preparation_loses_its_marks_when_the_head_fails_and_a_restaged_tip_stays_unverified(self):
        batch = self.open_batch()
        self.verify_head()
        self.controller.tick()
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.controller.release_task(task.task_id, task.claim_token, "prepared_clean")
        self.assertEqual(self.row(batch)["pre_rebase_verified"], task.tip)
        failed = self.head()
        self.fail_head()
        kept = self.row(batch)
        self.assertEqual(
            (kept["pre_rebase_tip"], kept["pre_rebase_prepared"], kept["pre_rebase_verified"]),
            (task.tip, None, None),
            "the chain is kept; it is no longer prepared or verified",
        )
        [entry] = self.controller.store.journal_entries("pre-rebase-discarded")
        self.assertEqual((entry["detail"]["reason"], entry["detail"]["chain_kept"]), ("head-failed", True))
        # The same tip staged again unchanged at a later version, with a fresh local pass, is still not
        # known-good: CI failed it once.
        version = failed["version"] + 1
        self.controller._record_tip(failed["id"], version, failed["tip"], self.clock())
        self.controller.store.update("batches", {"id": failed["id"]}, version=version, verified_tip=failed["tip"])
        self.assertFalse(self.controller._head_tip_verified(self.head()))

    def test_a_preserved_preparation_on_a_failed_tip_is_not_current(self):
        batch = self.open_batch()
        self.verify_head()
        self.controller.tick()
        task = self.controller.claim_task("worker-1", "admin-worker")
        row = self.controller.store.row("tasks", {"id": task.task_id})
        self.controller._set_state("emergency_preserved", {str(task.task_id): row["onto"]})
        self.assertTrue(self.controller._pre_rebased_prepare_current(row, self.row(batch)))
        attempt = self.controller._current_attempt(self.head())
        self.controller.store.update("ci_attempts", {"id": attempt["id"]}, outcome="source-failure")
        self.assertFalse(self.controller._pre_rebased_prepare_current(row, self.row(batch)))

    def test_sealing_from_a_verified_preparation_makes_the_new_head_known_good(self):
        batch = self.open_batch()
        self.verify_head()
        self.controller.tick()
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.controller.release_task(task.task_id, task.claim_token, "prepared_clean")
        self.assertEqual(self.row(batch)["pre_rebase_verified"], task.tip)
        self.land_head()
        head = self.head()
        self.assertEqual((head["id"], head["tip"], head["verified_tip"]), (batch["id"], task.tip, task.tip))
        self.assertTrue(self.controller._head_tip_verified(head))
        [rebased] = [e for e in self.controller.store.journal_entries("rebased") if e["batch_id"] == batch["id"]]
        self.assertTrue(rebased["detail"]["verified"])

    def test_sealing_from_an_unverified_preparation_leaves_the_new_head_unverified(self):
        batch = self.open_batch()
        self.verify_head()
        self.controller.tick()
        preparer = self.agent("preparer", 202, ("P202.lean", "fixed on the head\n"), verified=False)
        result = preparer.run(self.controller)
        self.assertTrue(result.accepted, result)
        self.assertEqual(self.row(batch)["pre_rebase_verified"], None)
        self.land_head()
        head = self.head()
        self.assertEqual((head["id"], head["tip"], head["verified_tip"]), (batch["id"], result.tip, None))


class VerificationSnapshot(PreRebasedCase):
    """Decision 174, step 3: the next batch's verification on the head's tip is a frozen snapshot. Its
    membership is sealed when the preparation is created, later arrivals go to the following batch,
    and the next head seals as exactly the verified tip."""

    def test_later_arrivals_go_to_the_following_batch_and_the_head_seals_as_the_verified_tip(self):
        batch = self.open_batch()
        self.assertFalse(batch["sealed"])
        self.verify_head()
        self.controller.tick()
        [prepare] = self.pre_rebased_tasks()
        frozen = self.row(batch)
        self.assertTrue(frozen["sealed"], "sealed when its verification starts")
        [entry] = [
            e
            for e in self.controller.store.journal_entries("successor-sealed")
            if e["detail"].get("reason") == "verification-snapshot"
        ]
        self.assertEqual((entry["batch_id"], entry["detail"]["size"]), (batch["id"], 2))
        self.approve(203, {"P203.lean": "203\n"})
        self.controller.tick()
        following = self.controller.input_for(PROJECT, 203)["batch_id"]
        self.assertNotEqual(following, batch["id"], "a later arrival goes to the following batch")
        self.assertEqual([m["number"] for m in self.controller._members(batch["id"])], [201, 202])
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.assertEqual(task.task_id, prepare["id"])
        self.controller.release_task(task.task_id, task.claim_token, "prepared_clean")
        self.land_head()
        head = self.head()
        self.assertEqual((head["id"], head["tip"], head["verified_tip"]), (batch["id"], task.tip, task.tip))
        self.assertEqual(self.github.runs[-1].head_sha, task.tip, "staging builds the exact verified tip")
        self.assertEqual(self.controller.store.row("batches", {"id": following})["state"], "open")

    def test_an_already_sealed_batch_is_not_sealed_again(self):
        batch = self.open_batch()
        self.controller.store.update("batches", {"id": batch["id"]}, sealed=1, sealed_at=self.clock())
        self.verify_head()
        self.controller.tick()
        self.assertEqual(len(self.pre_rebased_tasks()), 1)
        snapshots = [
            e
            for e in self.controller.store.journal_entries("successor-sealed")
            if e["detail"].get("reason") == "verification-snapshot"
        ]
        self.assertEqual(snapshots, [])

    def test_without_a_verification_the_batch_keeps_taking_members(self):
        batch = self.open_batch()
        self.assertEqual(self.pre_rebased_tasks(), [], "the head is not known-good")
        self.approve(203, {"P203.lean": "203\n"})
        self.controller.tick()
        self.assertFalse(self.row(batch)["sealed"])
        self.assertEqual(self.controller.input_for(PROJECT, 203)["batch_id"], batch["id"])


class EarlyStaging(PreRebasedCase):
    """Decisions 199 B and 200: the next batch's verified preparation on the head's tip is staged at once,
    based on the head's tip, and adopted when the head lands as that base."""

    def setUp(self):
        super().setUp()
        self.controller.set_setting("early_staging_enabled", True, "t")

    def prepared(self):
        """A head staging a known-good tip, and the next batch prepared clean on it; one more tick."""
        batch = self.open_batch()
        self.verify_head()
        self.controller.tick()
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.assertIn("pre_rebased", task.extra)
        self.controller.release_task(task.task_id, task.claim_token, "prepared_clean")
        self.assertEqual(self.row(batch)["pre_rebase_verified"], task.tip)
        self.controller.tick()
        return self.row(batch), task.tip

    def early(self, batch):
        return [
            a for a in self.controller.store.rows("ci_attempts", {"batch_id": batch["id"]}, order="id") if a["early"]
        ]

    def run_for(self, sha):
        [run] = [r for r in self.github.runs if r.head_sha == sha]
        return run

    def finish(self, *runs):
        """Complete exactly `runs` and deliver their status events."""
        held = [(r, r.verdict) for r in self.github.runs if r not in runs and r.status != "completed"]
        for run, _ in held:
            run.verdict = "lost"
        try:
            self.github.complete_runs()
        finally:
            for run, verdict in held:
                run.verdict = verdict
        for run in runs:
            for context in VERDICT_CONTEXTS:
                self.controller.handle_event("status", {"sha": run.head_sha, "context": context})

    def requested(self, batch):
        return feeds.observation_feed(feeds.feed_source(self.controller), PROJECT, "main", batch["id"])[
            "requested_batch"
        ]

    def test_off_by_default_and_nothing_is_sent_while_off(self):
        self.assertFalse(DEFAULT_SETTINGS["early_staging_enabled"], "an operator turns it on")
        self.controller.set_setting("early_staging_enabled", False, "t")
        batch, tip = self.prepared()
        self.assertEqual(self.early(batch), [])
        self.assertEqual([r.head_sha for r in self.github.runs], [self.head()["tip"]])

    def test_the_prepared_tip_is_staged_on_the_heads_tip_and_reported_running(self):
        batch, tip = self.prepared()
        head = self.head()
        [attempt] = self.early(batch)
        self.assertEqual(
            (attempt["head_sha"], attempt["base_sha"], attempt["batch_version"], attempt["generation"]),
            (tip, head["tip"], batch["version"], batch["version"] + 1),
        )
        self.assertEqual(
            (attempt["early"], attempt["dispatch_kind"], attempt["dispatch_state"]), (1, "staging", "accepted")
        )
        run = self.run_for(tip)
        self.assertEqual((run.base_sha, run.batch_id), (head["tip"], str(batch["id"])))
        self.assertEqual(loads(attempt["repair_outputs_revs"], [])[0], head["tip"], "warm from the head's tip")
        requested = self.requested(batch)
        self.assertEqual(
            (requested["state"], requested["head_sha"], requested["base_sha"]), ("running", tip, head["tip"])
        )
        branch = requested["train"]["staging_ref"]
        self.assertEqual(branch, f"staging-candidate-{attempt['id']}-{batch['version'] + 1}")
        self.assertIn(("update_ref", (f"refs/heads/{branch}", tip)), self.github.calls)
        self.assertIsNone(self.row(batch)["first_dispatch_at"], "not yet the head's dispatch")
        self.assertEqual(self.controller.status()["open_batches"][0]["early_staging"]["attempt_id"], attempt["id"])
        self.controller.tick()
        self.assertEqual(len(self.early(batch)), 1, "sent once")

    def test_a_passed_early_run_lands_as_soon_as_the_head_has(self):
        batch, tip = self.prepared()
        head = self.head()
        self.finish(self.run_for(tip))
        self.controller.tick()
        [attempt] = self.early(batch)
        self.assertEqual(attempt["outcome"], "pass")
        self.assertEqual(self.requested(batch)["state"], "waiting", "no longer running once it finished")
        runs = len(self.github.runs)
        self.finish(self.run_for(head["tip"]))
        self.controller.tick()  # the head lands
        self.controller.tick()  # the next batch seals as the prepared tip, adopts its pass and promotes
        self.controller.tick()
        self.assertEqual(len(self.github.runs), runs, "no second run of the same tip")
        landed = self.row(batch)
        self.assertEqual((landed["state"], landed["tip"]), ("landed", tip))
        self.assertEqual(self.repo.main_sha(), tip)
        adopted = self.controller.store.row("ci_attempts", {"id": attempt["id"]})
        self.assertEqual((adopted["early"], adopted["batch_version"]), (2, landed["version"]))
        [entry] = self.controller.store.journal_entries("early-staging-adopted")
        self.assertEqual((entry["batch_id"], entry["detail"]["outcome"]), (batch["id"], "pass"))

    def test_a_running_early_run_becomes_the_heads_run(self):
        batch, tip = self.prepared()
        head = self.head()
        self.finish(self.run_for(head["tip"]))
        self.controller.tick()
        self.controller.tick()
        sealed = self.head()
        self.assertEqual((sealed["id"], sealed["tip"], sealed["base"]), (batch["id"], tip, head["tip"]))
        [attempt] = self.early(batch)
        self.assertEqual(self.controller._current_attempt(sealed)["id"], attempt["id"])
        requested = self.requested(sealed)
        self.assertEqual((requested["state"], requested["head_sha"]), ("running", tip))
        self.assertEqual(
            requested["train"]["staging_ref"], f"staging-candidate-{attempt['id']}-{attempt['generation']}"
        )
        self.assertIsNotNone(self.head()["first_dispatch_at"])
        runs = len(self.github.runs)
        self.finish(self.run_for(tip))
        self.controller.tick()
        self.controller.tick()
        self.assertEqual(len(self.github.runs), runs)
        self.assertEqual(self.row(batch)["state"], "landed")

    def test_an_early_source_failure_goes_straight_to_the_heads_repair(self):
        batch, tip = self.prepared()
        head = self.head()
        run = self.run_for(tip)
        run.verdict, run.diagnostics = "fail", [{"kind": "compiler", "module": "P202.lean", "message": "boom"}]
        self.finish(run)
        self.controller.tick()
        self.assertEqual(self.early(batch)[0]["outcome"], "source-failure")
        self.finish(self.run_for(head["tip"]))
        self.controller.tick()
        self.controller.tick()
        sealed = self.head()
        self.assertEqual(sealed["id"], batch["id"])
        self.assertFalse(self.controller._head_tip_verified(sealed), "CI failed the tip")
        [task] = self.controller.store.rows("tasks", {"batch_id": batch["id"], "state": "open", "kind": "repair"})
        [adopted] = self.early(batch)
        self.assertEqual((task["ci_attempt_id"], adopted["early"]), (adopted["id"], 2), "the early run's own findings")
        self.assertEqual(loads(task["diagnostics"], [])[0]["message"], "boom")

    def test_the_early_run_is_cancelled_when_the_head_fails(self):
        batch, tip = self.prepared()
        head = self.head()
        run = self.run_for(head["tip"])
        run.verdict, run.diagnostics = "fail", [{"kind": "compiler", "module": "A.lean", "message": "boom"}]
        self.finish(run)
        self.controller.tick()
        self.controller.tick()
        [attempt] = self.early(batch)
        self.assertEqual(attempt["outcome"], "superseded")
        self.assertIsNotNone(attempt["cancelled_at"])
        self.assertEqual(self.run_for(tip).conclusion, "cancelled")
        self.assertNotEqual(self.requested(batch)["state"], "running", "it can no longer post a verdict")
        [entry] = self.controller.store.journal_entries("early-staging-cancelled")
        # #999 discards the preparation made on the failed tip in the same pass.
        self.assertIn(
            entry["detail"]["reason"],
            ("the batch's prepared tip changed", f"head {head['id']} failed CI on the source"),
        )

    def test_the_early_run_is_cancelled_when_the_heads_tip_moves(self):
        batch, tip = self.prepared()
        head = self.head()
        self.controller.store.update("batches", {"id": head["id"]}, tip="1" * 40)
        self.controller._early_staging(self.clock())
        [attempt] = self.early(batch)
        self.assertEqual((attempt["outcome"], self.run_for(tip).conclusion), ("superseded", "cancelled"))
        [entry] = self.controller.store.journal_entries("early-staging-cancelled")
        self.assertEqual(entry["detail"]["reason"], f"head {head['id']}'s tip moved")

    def test_a_completed_run_awaiting_its_statuses_is_settled_when_invalid(self):
        batch, tip = self.prepared()
        run = self.run_for(tip)
        run.status = "completed"  # GitHub reports it done; its statuses are not delivered yet
        [attempt] = self.early(batch)
        self.controller.store.update("ci_attempts", {"id": attempt["id"]}, run_status="completed")
        self.controller.set_setting("early_staging_enabled", False, "t")
        self.controller._early_staging(self.clock())
        [attempt] = self.early(batch)
        self.assertEqual(attempt["outcome"], "superseded")
        self.assertIsNotNone(attempt["cancelled_at"])
        self.assertNotEqual(self.requested(batch)["state"], "running")

    def test_an_early_pass_never_promotes_a_head_that_sealed_without_it(self):
        batch, tip = self.prepared()
        self.finish(self.run_for(tip))
        self.controller.tick()
        self.assertEqual(self.early(batch)[0]["outcome"], "pass")
        # The batch becomes the head at the same version without adopting (the head ahead was removed).
        head = self.head()
        self.controller.store.update("batches", {"id": head["id"]}, state="removed")
        self.controller.store.update("batches", {"id": batch["id"]}, state="head")
        sealed = self.row(batch)
        self.assertIsNone(self.controller._current_attempt(sealed), "the early pass is not the head's attempt")
        self.controller._promote(sealed, self.early(batch)[0], self.clock())
        self.assertIsNone(self.controller.store.row("outbox", {"kind": "promote"}), "another tip: not promoted")

    def test_rejected_early_dispatches_do_not_use_the_retry(self):
        self.controller.set_setting("infrastructure_retry_backoff_seconds", 0, "t")
        batch, tip = self.prepared()
        [attempt] = self.early(batch)
        for _ in range(3):
            self.controller.store.insert(
                "ci_attempts",
                **{
                    k: v
                    for k, v in attempt.items()
                    if k not in ("id", "run_id", "outcome", "dispatch_state", "cancelled_at")
                },
                outcome="infrastructure",
                dispatch_state="rejected",
            )
        self.controller.store.update("ci_attempts", {"id": attempt["id"]}, outcome="infrastructure")
        self.assertIsNone(self.controller._early_staging_blocked(self.row(batch), self.head()))

    def test_no_early_run_on_a_control_lane_head(self):
        batch = self.open_batch()
        self.verify_head()
        self.controller.store.update("batches", {"id": self.head()["id"]}, lane="control")
        self.assertEqual(
            self.controller._early_staging_blocked(dict(self.row(batch), sealed=1), self.head()),
            f"head {self.head()['id']} is not an ordinary batch",
        )

    def test_turning_it_off_cancels_the_live_run(self):
        batch, tip = self.prepared()
        self.controller.set_setting("early_staging_enabled", False, "t")
        self.controller.tick()
        [attempt] = self.early(batch)
        self.assertEqual((attempt["outcome"], self.run_for(tip).conclusion), ("superseded", "cancelled"))
        self.finish(self.run_for(self.head()["tip"]))
        self.controller.tick()
        self.controller.tick()
        sealed = self.head()
        self.assertEqual(sealed["id"], batch["id"])
        self.assertNotEqual(self.controller._current_attempt(sealed)["id"], attempt["id"], "staged afresh")

    def test_an_unverified_preparation_is_not_sent_early(self):
        batch = self.open_batch()
        self.verify_head()
        self.controller.tick()
        preparer = ScriptedAgent(
            "preparer",
            "admin-worker",
            self.repo,
            self.root / "preparer",
            lambda _: {f"{PROJECT}#202": Resolution({"P202.lean": "fixed\n"}, explanation="Fixed.")},
            verified=False,
        )
        self.assertTrue(preparer.run(self.controller).accepted)
        self.controller.tick()
        self.assertEqual(self.early(batch), [])

    def test_a_queued_early_run_gives_way_to_the_heads_rerun(self):
        self.controller.set_setting("infrastructure_retry_backoff_seconds", 0, "t")
        batch, tip = self.prepared()
        head = self.head()
        run = self.run_for(head["tip"])
        run.verdict = "infrastructure"
        self.finish(run)
        self.controller.tick()
        first = self.early(batch)[0]
        self.assertEqual(first["outcome"], "superseded")
        self.assertEqual(
            [r for r in self.github.runs if r.head_sha == tip][0].conclusion, "cancelled", "it had not started"
        )
        self.controller.tick()
        head_runs = [r for r in self.github.runs if r.head_sha == head["tip"]]
        early_runs = [r for r in self.github.runs if r.head_sha == tip]
        self.assertEqual((len(head_runs), len(early_runs)), (2, 2))
        self.assertLess(self.github.runs.index(head_runs[1]), self.github.runs.index(early_runs[1]), "sent behind it")
        self.assertEqual(self.early(batch)[-1]["outcome"], "pending")

    def test_infrastructure_failures_of_the_early_run_are_retried_once(self):
        self.controller.set_setting("infrastructure_retry_backoff_seconds", 0, "t")
        batch, tip = self.prepared()
        for _ in range(2):
            run = [r for r in self.github.runs if r.head_sha == tip][-1]
            run.verdict = "infrastructure"
            self.finish(run)
            self.controller.tick()
            self.controller.tick()
        self.assertEqual(len(self.early(batch)), 2, "the first run and one retry")
        self.assertEqual(
            [a["outcome"] for a in self.early(batch)], ["infrastructure", "infrastructure"], self.early(batch)
        )


class Attestation(PreRebasedCase):
    """Decision 200: the worker's checks take main's pin and policy (the offer's `policy_commit`), and the
    controller keeps the worker's attestation of a passing verification for the tip it names."""

    POLICY = {
        "README.md": "readme\n",
        "Shared.lean": "line one\nline two\nline three\n",
        "tauceti.toml": '[tools.tools]\nrepo = "TauCetiProject/TauCetiTools"\nref = "main"\n',
        "scripts/lint-baseline.txt": "",
    }

    def setUp(self):
        ControllerCase.setUp(self)
        self.controller.store.close()
        self.tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp2.cleanup)
        self.root = Path(self.tmp2.name)
        self.controller, self.github, self.repo, self.clock = make_controller(self.root, files=self.POLICY)
        self.addCleanup(self.controller.store.close)
        self.github.admins.add("admin-worker")
        self.controller.set_setting("repair_concurrency", 2, "t")
        self.controller.set_setting("prepare_min_members", 2, "t")
        self.controller.set_setting("prepare_quiet_seconds", 0, "t")

    def note(self, of, batch_id=None, **changes):
        """An attestation of `of` from batch `batch_id`'s own pool (default the newest batch's)."""
        shown = chain._git(self.repo.clone, "rev-parse", f"{of}^{{tree}}")
        tree = shown.stdout.strip() if shown.returncode == 0 else "0" * 40
        if batch_id is None:
            batch_id = max(b["id"] for b in self.controller.store.rows("batches", {}))
        note = {
            "schema": "tauceti-queue.attestation/v1",
            "tip": of,
            "tree": tree,
            "policy_commit": self.controller._canonical,
            "tools_commit": "TauCetiProject/TauCetiTools@" + "a" * 40,
            "lint_scope": "full",
            "sandbox": True,
            "verifier_isolated": True,
            "toolchain": "",
            "outputs_published": True,
            "artifact_pool": {"scope": "batch", "batch_id": str(batch_id), "seeds": []},
        }
        note.update(changes)
        return note

    def problem(self, checked, **changes):
        """Whether the head's attestation of `checked` counts."""
        head = self.head()["id"]
        return self.controller._attestation_problem(json.dumps(self.note(checked, head, **changes)), checked, head)

    def test_an_attestation_counts_only_from_the_batchs_own_pool_seeded_with_what_lands(self):
        # Decision 202: the pool must be the batch's own, and each repair-cache seed must land with the tip.
        batch = self.open_batch()
        head = self.head()
        tip = head["tip"]
        shared = "the verification restored from an artifact pool shared across batches"
        for pool in (None, {"scope": "shared"}, {"scope": "unknown"}, "batch"):
            self.assertEqual(self.problem(tip, artifact_pool=pool), shared)
        other = {"scope": "batch", "batch_id": str(batch["id"]), "seeds": []}
        self.assertEqual(
            self.problem(tip, artifact_pool=other), "the verification restored from another batch's artifact pool"
        )
        self.assertEqual(
            self.controller._attestation_problem(json.dumps(self.note(tip, head["id"])), tip, None),
            "the verification restored from another batch's artifact pool",
        )

        def seeded(*revisions, packages="seed"):
            seeds = [{"service": "tauceti-repair", "revision": r, "packages": packages} for r in revisions]
            return self.problem(tip, artifact_pool={"scope": "batch", "batch_id": str(head["id"]), "seeds": seeds})

        def clean(*revisions):
            for revision in revisions:
                self.controller.store.execute(
                    "INSERT OR IGNORE INTO output_provenance (tip, batch_id, recorded_at) VALUES (?, ?, 0)",
                    (revision, head["id"]),
                )

        self.assertEqual(
            self.problem(tip, artifact_pool={"scope": "batch", "batch_id": str(head["id"])}),
            "the attestation does not list its artifact pool's seeds",
        )
        self.assertEqual(seeded("x"), "the attestation lists an invalid artifact pool seed")
        # A fetch with candidate-writable packages could have fetched anything into the pool.
        self.assertEqual(
            seeded(tip, packages="private"), "a fetch into the artifact pool ran with candidate-writable packages"
        )
        self.assertEqual(
            self.problem(
                tip,
                artifact_pool={
                    "scope": "batch",
                    "batch_id": str(head["id"]),
                    "seeds": [{"service": "mathlib", "revision": "", "packages": "seed"}],
                },
            ),
            None,
        )
        # Outputs nobody recorded as built from a clean batch pool (any built before decision 202) do not count.
        self.assertEqual(
            seeded(tip),
            f"the artifact pool was seeded with {tip[:12]}'s outputs, whose own pool is not known clean",
        )
        # The tip itself, its ancestors (main), and the batch's own tips land with it.
        clean(tip, head["base"], self.controller._canonical)
        self.assertIsNone(seeded(tip, head["base"], self.controller._canonical))
        # Outputs a failed staging run published to the unaudited scope never count, even for a revision whose
        # own worker-built outputs have clean provenance.
        unaudited = [{"service": "tauceti-unaudited", "revision": tip, "packages": "seed"}]
        self.assertEqual(
            self.problem(tip, artifact_pool={"scope": "batch", "batch_id": str(head["id"]), "seeds": unaudited}),
            f"the artifact pool was seeded with {tip[:12]}'s unaudited staging outputs",
        )
        from tauceti_queue import controller as controller_module
        from tauceti_queue import repair

        self.assertEqual(controller_module.UNAUDITED_SEED_SERVICE, repair.UNAUDITED_SERVICE)
        # Another batch's unlanded tip does not: its outputs may be of members that never land.
        unrelated = run_git(self.repo.scratch, "commit-tree", "-m", "elsewhere", f"{tip}^{{tree}}").strip()
        run_git(self.repo.scratch, "push", "-q", "origin", f"{unrelated}:refs/heads/unrelated")
        chain.git(self.repo.clone, "fetch", "-q", "origin", "unrelated")
        clean(unrelated)
        self.assertEqual(
            seeded(tip, unrelated),
            f"the artifact pool was seeded with {unrelated[:12]}'s outputs, which do not land with this tip",
        )
        # The tip a batch landed as does count.
        self.controller.store.update("batches", {"id": batch["id"]}, tip=unrelated, state="landed")
        self.assertIsNone(seeded(unrelated))

    def test_operator_seeded_outputs_are_listed_for_their_batch_and_never_attest(self):
        # Decision 298: an operator's verified build, published to the repair cache, is restored by the
        # batch's repair tasks and staging runs, but never gives an attestation's pool clean provenance.
        batch = self.open_batch()
        head = self.head()
        tip, seed = head["tip"], "5" * 40
        refused = self.controller.record_seeded_outputs(head["id"], "not-a-sha", "kim-em")
        self.assertFalse(refused["seeded"])
        self.assertFalse(self.controller.record_seeded_outputs(10_000, seed, "kim-em")["seeded"])
        self.assertFalse(self.controller.record_seeded_outputs(head["id"], seed, "")["seeded"])
        # Never a revision a batch reached or a worker published: those outputs are the worker's.
        self.assertFalse(self.controller.record_seeded_outputs(head["id"], tip, "kim-em")["seeded"])
        answer = self.controller.record_seeded_outputs(head["id"], seed, "kim-em", artifacts=3, note="bump lead")
        self.assertEqual((answer["seeded"], answer["operator"], answer["repeated"]), (True, "kim-em", False))
        self.assertTrue(self.controller.record_seeded_outputs(head["id"], seed, "kim-em")["repeated"])
        row = self.controller.store.row("seeded_outputs", {"batch_id": head["id"], "revision": seed})
        self.assertEqual((row["operator"], row["artifacts"], row["note"]), ("kim-em", 3, "bump lead"))
        self.assertIn(seed, self.controller._repair_outputs_revs(head))
        if batch["id"] != head["id"]:
            self.assertNotIn(seed, self.controller._repair_outputs_revs(batch), "only the batch it was seeded for")
        # Even when a worker's own clean outputs exist for the same revision.
        self.controller.store.execute(
            "INSERT OR IGNORE INTO output_provenance (tip, batch_id, recorded_at) VALUES (?, ?, 0)", (seed, head["id"])
        )
        pool = {
            "scope": "batch",
            "batch_id": str(head["id"]),
            "seeds": [{"service": "tauceti-repair", "revision": seed, "packages": "seed"}],
        }
        self.assertEqual(
            self.problem(tip, artifact_pool=pool),
            f"the artifact pool was seeded with {seed[:12]}'s operator-seeded outputs",
        )
        journal = [row for row in self.controller.store.rows("journal") if row["kind"] == "outputs-seeded"]
        self.assertEqual(len(journal), 2)

    def test_a_submission_records_its_outputs_clean_only_from_a_qualifying_pool(self):
        self.open_batch()
        head = self.head()
        tip = head["tip"]
        pool = {"scope": "batch", "batch_id": str(head["id"]), "seeds": []}
        self.controller._record_provenance({"artifact_pool": {"scope": "shared"}}, tip, head["id"], 1.0)
        self.controller._record_provenance(json.dumps({"artifact_pool": pool}), tip, head["id"] + 1, 1.0)
        self.controller._record_provenance("not json", tip, head["id"], 1.0)
        self.assertIsNone(self.controller.store.row("output_provenance", {"tip": tip}))
        # A seed without provenance of its own breaks the chain: the record is not made.
        unknown = dict(pool, seeds=[{"service": "tauceti-repair", "revision": "e" * 40, "packages": "seed"}])
        self.controller._record_provenance({"artifact_pool": unknown}, tip, head["id"], 1.0)
        self.assertIsNone(self.controller.store.row("output_provenance", {"tip": tip}))
        # A clean release's notes are the attestation itself.
        self.controller._record_provenance({"attestation": {"artifact_pool": pool}}, tip, head["id"], 1.0)
        self.assertEqual(self.controller.store.row("output_provenance", {"tip": tip})["batch_id"], head["id"])

    def test_the_offer_names_main_as_the_policy_commit(self):
        self.open_batch()
        self.verify_head()
        self.controller.tick()
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.assertEqual(task.extra["policy_commit"], self.controller._canonical)

    def test_an_attestation_counts_only_when_it_used_mains_policy_on_exactly_the_tip(self):
        self.open_batch()
        tip = self.head()["tip"]
        self.assertIsNone(self.problem(tip))
        self.assertEqual(self.controller._attestation_problem(None, tip, self.head()["id"]), "no attestation")
        self.assertEqual(self.problem(tip, tip="0" * 40), "the attestation is of another tip")
        self.assertEqual(self.problem(tip, tree="0" * 40), "the attestation names another tree")
        self.assertEqual(self.problem(tip, sandbox=False), "the verification ran outside the build sandbox")
        self.assertEqual(
            self.problem(tip, verifier_isolated=False),
            "the verification's scripts and drivers were writable by candidate code",
        )
        for commit in (
            "TauCetiProject/TauCetiTools@",
            "TauCetiProject/TauCetiTools@main",
            "TauCetiProject/TauCetiTools@x",
        ):
            self.assertEqual(self.problem(tip, tools_commit=commit), "the verification used another TauCetiTools")
        self.assertEqual(self.problem(tip, lint_scope="changed"), "the verification did not run the whole-library lint")
        self.assertEqual(
            self.problem(tip, policy_commit=None), "the verification used the candidate's own tools and policy"
        )
        self.assertEqual(
            self.problem(tip, tools_commit="someone/TauCetiTools@" + "a" * 40),
            "the verification used another TauCetiTools",
        )
        # A policy commit whose scripts/ differ from main's does not count.
        self.repo.write_files({"scripts/lint-baseline.txt": "TauCeti.x\n"})

        def run(*a):
            return run_git(self.repo.scratch, *a)

        run("add", "-A")
        run("commit", "-q", "-m", "other policy")
        other = run("rev-parse", "HEAD").strip()
        run("push", "-q", "origin", f"{other}:refs/heads/elsewhere")
        chain.git(self.repo.clone, "fetch", "-q", "origin", "elsewhere")
        self.assertEqual(self.problem(tip, policy_commit=other), "the verification's scripts is not main's")

    def test_a_clean_preparation_attests_its_tip_and_the_seal_carries_it_to_the_head(self):
        batch = self.open_batch()
        self.verify_head()
        self.controller.tick()
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.controller.release_task(
            task.task_id, task.claim_token, "prepared_clean", notes={"attestation": self.note(task.tip)}
        )
        self.assertEqual(json.loads(self.row(batch)["pre_rebase_attestation"])["tip"], task.tip)
        self.assertIsNone(self.controller.status()["open_batches"][0]["pre_rebase"]["attestation_problem"])
        self.land_head()
        head = self.head()
        self.assertEqual((head["id"], head["tip"]), (batch["id"], task.tip))
        self.assertIsNone(self.controller._attestation_problem(head["attestation"], head["tip"], head["id"]))
        self.assertIsNone(self.controller.status()["head"]["attestation_problem"])

    def test_an_attestation_of_another_tip_is_not_kept(self):
        batch = self.open_batch()
        self.verify_head()
        self.controller.tick()
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.controller.release_task(
            task.task_id, task.claim_token, "prepared_clean", notes={"attestation": self.note("0" * 40)}
        )
        self.assertIsNone(self.row(batch)["pre_rebase_attestation"])
        self.assertEqual(
            self.controller.status()["open_batches"][0]["pre_rebase"]["attestation_problem"], "no attestation"
        )

    def test_the_attestation_is_discarded_with_the_verified_mark(self):
        batch = self.open_batch()
        self.verify_head()
        self.controller.tick()
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.controller.release_task(
            task.task_id, task.claim_token, "prepared_clean", notes={"attestation": self.note(task.tip)}
        )
        head = self.head()
        attempt = self.controller._current_attempt(head)
        self.controller.store.update("ci_attempts", {"id": attempt["id"]}, outcome="source-failure")
        self.controller._discard_unverified_pre_rebase(self.clock())
        self.assertIsNone(self.row(batch)["pre_rebase_attestation"])


class AttestedLanding(Attestation):
    """Decision 200: a tip whose accepted attestation counts is sent as an attested landing, which pr-build
    lands without rebuilding; an attested run that does not pass falls back to full staging."""

    def setUp(self):
        super().setUp()
        self.controller.set_setting("early_staging_enabled", True, "t")
        self.controller.set_setting("attested_landing_enabled", True, "t")
        self.controller.set_setting("infrastructure_retry_backoff_seconds", 0, "t")

    def prepared(self, **note):
        batch = self.open_batch()
        self.verify_head()
        self.controller.tick()
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.controller.release_task(
            task.task_id, task.claim_token, "prepared_clean", notes={"attestation": self.note(task.tip, **note)}
        )
        self.controller.tick()
        return self.row(batch), task.tip

    def early(self, batch):
        return [
            a for a in self.controller.store.rows("ci_attempts", {"batch_id": batch["id"]}, order="id") if a["early"]
        ]

    def runs_for(self, sha):
        return [r for r in self.github.runs if r.head_sha == sha]

    def finish(self, *runs):
        held = [(r, r.verdict) for r in self.github.runs if r not in runs and r.status != "completed"]
        for run, _ in held:
            run.verdict = "lost"
        try:
            self.github.complete_runs()
        finally:
            for run, verdict in held:
                run.verdict = verdict
        for run in runs:
            for context in VERDICT_CONTEXTS:
                self.controller.handle_event("status", {"sha": run.head_sha, "context": context})

    def test_off_by_default_an_attested_tip_is_staged_in_full(self):
        self.assertFalse(DEFAULT_SETTINGS["attested_landing_enabled"], "an operator turns it on")
        self.controller.set_setting("attested_landing_enabled", False, "t")
        batch, tip = self.prepared()
        [attempt] = self.early(batch)
        self.assertEqual(attempt["dispatch_kind"], "staging")
        self.assertEqual(self.github.dispatches[-1]["event_type"], "tauceti-bors-staging")

    def test_an_accepted_attestation_is_sent_as_an_attested_landing_and_reported_to_pr_build(self):
        batch, tip = self.prepared()
        [attempt] = self.early(batch)
        self.assertEqual(attempt["dispatch_kind"], "attested")
        self.assertEqual(self.github.dispatches[-1]["event_type"], "tauceti-bors-attested")
        requested = feeds.observation_feed(feeds.feed_source(self.controller), PROJECT, "main", batch["id"])[
            "requested_batch"
        ]
        tree = chain.git(self.repo.clone, "rev-parse", f"{tip}^{{tree}}").strip()
        self.assertEqual(
            (requested["state"], requested["attestation"]["tip"], requested["attestation"]["tree"]),
            ("running", tip, tree),
        )
        # It lands as the head's run once the head has landed.
        head = self.head()
        self.finish(self.runs_for(tip)[0])
        self.controller.tick()
        self.finish(self.runs_for(head["tip"])[0])
        for _ in range(3):
            self.controller.tick()
        self.assertEqual(self.repo.main_sha(), tip)
        self.assertEqual(len(self.runs_for(tip)), 1, "no full staging run")

    def test_an_attestation_that_does_not_count_is_staged_in_full(self):
        batch, tip = self.prepared(verifier_isolated=False)
        [attempt] = self.early(batch)
        self.assertEqual(attempt["dispatch_kind"], "staging")
        requested = feeds.observation_feed(feeds.feed_source(self.controller), PROJECT, "main", batch["id"])[
            "requested_batch"
        ]
        self.assertNotIn("attestation", requested)

    def test_an_attested_run_that_fails_is_an_infrastructure_failure_and_falls_back_to_full_staging(self):
        batch, tip = self.prepared()
        run = self.runs_for(tip)[0]
        run.verdict, run.diagnostics = "fail", [{"kind": "compiler", "module": "P202.lean", "message": "out-of-date"}]
        self.finish(run)
        self.controller.tick()
        self.controller.tick()
        first, second = self.early(batch)
        self.assertEqual((first["dispatch_kind"], first["outcome"]), ("attested", "infrastructure"))
        self.assertTrue(first["outcome_detail"].startswith("attested-fallback: "))
        self.assertFalse(self.controller._tip_failed(tip), "an attested failure says nothing about the source")
        self.assertEqual(second["dispatch_kind"], "staging", "then the tip is staged in full")
        self.assertEqual(self.github.dispatches[-1]["event_type"], "tauceti-bors-staging")
        [entry] = self.controller.store.journal_entries("attested-landing-fallback")
        self.assertEqual(entry["detail"]["tip"], tip)

    def test_the_fallback_holds_after_an_operator_supersedes_the_failed_attempt(self):
        batch, tip = self.prepared()
        run = self.runs_for(tip)[0]
        run.verdict = "fail"
        self.finish(run)
        self.controller.tick()
        first = self.early(batch)[0]
        self.controller.store.update("ci_attempts", {"id": first["id"]}, outcome="superseded")
        self.assertEqual(
            self.controller._dispatch_kind(
                self.row(batch), tip, first["base_sha"], self.row(batch)["pre_rebase_attestation"]
            ),
            "staging",
        )

    def test_a_head_that_changes_the_policy_files_gets_no_attested_early_run(self):
        batch = self.open_batch()
        self.verify_head()
        head = self.head()
        self.controller.tick()
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.controller.release_task(
            task.task_id, task.claim_token, "prepared_clean", notes={"attestation": self.note(task.tip)}
        )
        with mock.patch.object(self.controller, "_policy_unchanged", return_value=False) as unchanged:
            self.controller.tick()
            unchanged.assert_any_call(head["tip"])
        [attempt] = self.early(self.row(batch))
        self.assertEqual(attempt["dispatch_kind"], "staging")

    def test_a_passed_attested_run_whose_attestation_stopped_counting_is_staged_in_full(self):
        self.controller.set_setting("early_staging_enabled", False, "t")
        batch, tip = self.prepared()
        self.land_head()
        head = self.head()
        attempt = self.controller._current_attempt(head)
        self.assertEqual(attempt["dispatch_kind"], "attested")
        self.finish(self.runs_for(tip)[-1])
        self.controller.store.update("ci_attempts", {"id": attempt["id"]}, outcome="pass", run_status="completed")
        runs = len(self.github.runs)
        with mock.patch.object(self.controller, "_attested_still_counts", return_value=False):
            self.controller._ci(self.head(), self.clock())
        self.assertEqual(self.controller.store.row("ci_attempts", {"id": attempt["id"]})["outcome"], "superseded")
        promotions = [
            r
            for r in self.controller.store.rows("outbox", {"kind": "promote"})
            if loads(r["payload"], {})["batch_id"] == batch["id"]
        ]
        self.assertEqual(promotions, [], "not promoted")
        self.assertEqual(len(self.github.runs), runs + 1)
        self.assertEqual(self.github.dispatches[-1]["event_type"], "tauceti-bors-staging")

    def test_a_head_that_seals_attested_is_dispatched_as_an_attested_landing(self):
        self.controller.set_setting("early_staging_enabled", False, "t")
        batch, tip = self.prepared()
        self.assertEqual(self.early(batch), [])
        self.land_head()
        head = self.head()
        self.assertEqual((head["id"], head["tip"]), (batch["id"], tip))
        attempt = self.controller._current_attempt(head)
        self.assertEqual(attempt["dispatch_kind"], "attested")
        self.assertEqual(self.controller.status()["head"]["ci"]["kind"], "attested")


class PreRebaseBehindNext(PreRebasedCase):
    """Decision 294: while the next batch is prepared on the head's tip, the batch behind it is pre-rebased
    onto the next batch's pre-rebased chain, so its conflicts are resolved off the critical path."""

    def setUp(self):
        super().setUp()
        # Room for the next batch's preparation and the pre-rebase behind it, plus the head's slot.
        self.controller.set_setting("repair_concurrency", 3, "t")
        self.controller.set_setting("background_start_limit", 3, "t")
        real = self.controller._head_tip_verified

        def verified(head):
            return real(dict(head, verified_tip=head["tip"]) if head is not None else None)

        patcher = mock.patch.object(self.controller, "_head_tip_verified", side_effect=verified)
        patcher.start()
        self.addCleanup(patcher.stop)

    def next_and_behind(self, files):
        """A head on CI, the next batch (201, 202, touching `P201.lean`) sealed for the preparation of its
        pre-rebased chain, and a batch behind it holding 301 with `files` and 302."""
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        self.approve(201, {"P201.lean": "201\n"})
        self.approve(202, {"P202.lean": "202\n"})
        self.controller.tick()
        ahead = self.controller.store.row("batches", {"state": "open"})
        self.assertTrue(self.row(ahead)["sealed"], "sealed by its preparation's snapshot")
        [prepare] = self.pre_rebased_tasks()
        self.assertEqual(prepare["batch_id"], ahead["id"])
        self.approve(301, files)
        self.approve(302, {"P302.lean": "302\n"})
        self.controller.tick()
        [behind] = [
            b for b in self.controller.store.rows("batches", {"state": "open"}, order="id") if b["id"] != ahead["id"]
        ]
        return self.row(ahead), self.row(behind)

    def test_a_clean_batch_behind_is_pre_rebased_onto_the_next_batchs_chain(self):
        ahead, behind = self.next_and_behind({"P301.lean": "301\n"})
        self.assertEqual(
            (behind["pre_rebase_state"], behind["pre_rebase_onto"], behind["pre_rebase_source"]),
            ("clean", ahead["pre_rebase_tip"], behind["tip"]),
        )
        [entry] = [e for e in self.controller.store.journal_entries("pre-rebased") if e["batch_id"] == behind["id"]]
        self.assertEqual(entry["detail"]["behind_next"], ahead["id"])
        self.assertTrue(self.clone_file(behind["pre_rebase_tip"], "P201.lean"), "on top of the next batch")
        status = self.controller.status()["open_batches"][1]["pre_rebase"]
        self.assertEqual((status["current"], status["behind_next"]), (True, ahead["id"]))
        self.assertEqual(self.open_tasks_of(behind), [], "no own-base preparation competes with it")

    def clone_file(self, rev, path):
        return chain.git(self.controller.clone, "show", f"{rev}:{path}")

    def open_tasks_of(self, batch):
        return self.controller.store.rows("tasks", {"batch_id": batch["id"], "state": "open"}, order="id")

    def test_off_the_batch_behind_waits_until_the_next_batch_is_the_head(self):
        self.controller.set_setting("pre_rebase_overlap_enabled", False, "t")
        _, behind = self.next_and_behind({"P301.lean": "301\n"})
        self.assertEqual(behind["pre_rebase_state"], "")

    def test_a_conflict_behind_becomes_a_pre_rebase_task_onto_the_next_batchs_chain(self):
        ahead, behind = self.next_and_behind({"P201.lean": "301's version\n"})
        self.assertEqual(behind["pre_rebase_state"], "conflict")
        [task] = self.open_tasks_of(behind)
        self.assertEqual((task["kind"], task["onto"]), ("pre_rebase", ahead["pre_rebase_tip"]))
        conflict = loads(task["diagnostics"])[0]
        self.assertEqual((conflict["kind"], conflict["behind_next"]), ("conflict", ahead["id"]))
        self.assertIn("the next batch's pre-rebased tip", conflict["message"])
        ref = f"refs/tauceti-queue/batches/{ahead['id']}/pre-rebased/{ahead['pre_rebase_tip']}"
        self.assertEqual(self.repo.rev_parse(ref), ahead["pre_rebase_tip"], "published for the worker")
        own = self.controller.claim_task("worker-1", "admin-worker")
        self.assertEqual((own.kind, own.batch_id), ("prepare", ahead["id"]), "the next batch's preparation first")
        claimed = self.controller.claim_task("worker-2", "admin-worker")
        self.assertEqual(
            (claimed.kind, claimed.task_id, claimed.onto), ("pre_rebase", task["id"], ahead["pre_rebase_tip"])
        )
        self.assertIn(ref, claimed.retained_refs)

    def resolver(self, name):
        return ScriptedAgent(
            name,
            "admin-worker",
            self.repo,
            self.root / name,
            lambda _: {f"{PROJECT}#301": Resolution({"P201.lean": "201 and 301\n"}, explanation="Kept both.")},
        )

    def test_the_resolution_is_ready_when_the_next_batch_seals_so_its_preparation_starts_at_once(self):
        ahead, behind = self.next_and_behind({"P201.lean": "301's version\n"})
        preparing = self.controller.claim_task("worker-1", "admin-worker")
        agent = self.resolver("worker-2")
        resolving = agent.claim(self.controller)
        self.assertEqual(resolving.kind, "pre_rebase")
        tip = agent.produce(resolving)
        self.assertTrue(self.controller.submit_task(resolving.task_id, resolving.claim_token, tip).accepted)
        behind = self.row(behind)
        self.assertEqual((behind["pre_rebase_state"], behind["pre_rebase_tip"]), ("adopted", tip))
        # The next batch's preparation finds nothing to change; the head lands; the next batch seals as
        # its prepared tip, which is exactly what the batch behind was resolved onto.
        self.controller.release_task(preparing.task_id, preparing.claim_token, "prepared_clean")
        self.land_head()
        head = self.head()
        self.assertEqual((head["id"], head["tip"]), (ahead["id"], ahead["pre_rebase_tip"]))
        self.controller.tick()
        behind = self.row(behind)
        self.assertEqual((behind["pre_rebase_onto"], behind["pre_rebase_tip"]), (head["tip"], tip), "no new replay")
        [prepare] = self.pre_rebased_tasks()
        self.assertEqual((prepare["batch_id"], prepare["onto"], prepare["tip"]), (behind["id"], head["tip"], tip))
        self.assertEqual(
            self.controller.store.rows("tasks", {"batch_id": behind["id"], "kind": "pre_rebase", "state": "open"}),
            [],
            "no second conflict resolution after the seal",
        )

    def test_a_claimed_resolution_is_kept_when_the_next_batchs_chain_moves_and_carried_onto_it(self):
        ahead, behind = self.next_and_behind({"P201.lean": "301's version\n"})
        preparing = ScriptedAgent(
            "worker-1",
            "admin-worker",
            self.repo,
            self.root / "worker-1",
            lambda _: {f"{PROJECT}#202": Resolution({"P202.lean": "202 fixed\n"}, explanation="Fixed.")},
            verified=True,
        )
        prepare = preparing.claim(self.controller)
        self.assertEqual((prepare.kind, prepare.batch_id), ("prepare", ahead["id"]))
        agent = self.resolver("worker-2")
        resolving = agent.claim(self.controller)
        self.assertEqual(resolving.onto, ahead["pre_rebase_tip"])
        # The next batch's preparation is adopted with an edit: its pre-rebased tip moves.
        prepared = preparing.produce(prepare)
        self.assertTrue(
            self.controller.submit_task(
                prepare.task_id, prepare.claim_token, prepared, worker_notes=preparing.notes(prepared)
            ).accepted
        )
        moved = self.row(ahead)["pre_rebase_tip"]
        self.assertNotEqual(moved, ahead["pre_rebase_tip"])
        self.controller.tick()
        self.assertEqual(self.controller.store.row("tasks", {"id": resolving.task_id})["state"], "open", "kept")
        self.assertEqual(
            [e["detail"]["behind_next"] for e in self.controller.store.journal_entries("pre-rebase-preserved")],
            [ahead["id"]],
        )
        tip = agent.produce(resolving)
        self.assertTrue(self.controller.submit_task(resolving.task_id, resolving.claim_token, tip).accepted)
        self.controller.tick()
        behind = self.row(behind)
        self.assertEqual((behind["pre_rebase_state"], behind["pre_rebase_onto"]), ("adopted", moved), "carried")
        self.assertEqual(self.clone_file(behind["pre_rebase_tip"], "P201.lean"), "201 and 301\n")
        self.assertEqual(self.clone_file(behind["pre_rebase_tip"], "P202.lean"), "202 fixed\n")

    def handoff_with_a_resolution_onto_the_old_chain(self):
        """The next batch's preparation is adopted with an edit while a worker resolves the batch behind
        onto its old pre-rebased tip, and the head lands: the next batch is the head, on the new tip,
        and the resolution is still claimed. Returns the batch behind and the resolution's claim."""
        ahead, behind = self.next_and_behind({"P201.lean": "301's version\n"})
        preparing = ScriptedAgent(
            "worker-1",
            "admin-worker",
            self.repo,
            self.root / "worker-1",
            lambda _: {f"{PROJECT}#202": Resolution({"P202.lean": "202 fixed\n"}, explanation="Fixed.")},
            verified=True,
        )
        prepare = preparing.claim(self.controller)
        resolving = self.resolver("worker-2").claim(self.controller)
        self.assertEqual(resolving.onto, ahead["pre_rebase_tip"])
        prepared = preparing.produce(prepare)
        self.assertTrue(
            self.controller.submit_task(
                prepare.task_id, prepare.claim_token, prepared, worker_notes=preparing.notes(prepared)
            ).accepted
        )
        self.land_head()
        head = self.head()
        self.assertEqual(head["id"], ahead["id"])
        self.assertNotEqual(head["tip"], ahead["pre_rebase_tip"], "the preparation changed the tip")
        return behind, resolving

    def test_at_the_handoff_a_young_resolution_onto_the_old_chain_is_superseded_and_redone_on_the_head(self):
        behind, resolving = self.handoff_with_a_resolution_onto_the_old_chain()
        self.controller.tick()
        old = self.controller.store.row("tasks", {"id": resolving.task_id})
        self.assertEqual((old["state"], old["resolution"]), ("superseded", "handoff-onto-moved"))
        self.assertNotIn(str(resolving.task_id), self.controller._state("emergency_preserved") or {})
        self.assertIsNone(self.controller._state(f"behind_next:{behind['id']}"))
        [entry] = [
            e
            for e in self.controller.store.journal_entries("pre-rebase-superseded")
            if e["detail"].get("reason") == "handoff-onto-moved"
        ]
        self.assertEqual((entry["batch_id"], entry["detail"]["claimed"]), (behind["id"], True))
        [task] = self.open_tasks_of(behind)
        self.assertEqual((task["kind"], task["onto"]), ("pre_rebase", self.head()["tip"]), "resolved on the head")
        late = self.resolver("worker-2").produce(resolving)
        self.assertFalse(self.controller.submit_task(resolving.task_id, resolving.claim_token, late).accepted)
        self.assertEqual(self.open_tasks_of(behind), [task], "the late result is not adopted")

    def test_a_handoff_pre_rebase_task_seals_its_batch_so_insertions_cannot_force_a_second_one(self):
        behind, _ = self.handoff_with_a_resolution_onto_the_old_chain()
        self.controller.tick()
        self.assertTrue(self.row(behind)["sealed"])
        [entry] = [
            e for e in self.controller.store.journal_entries("successor-sealed") if e["batch_id"] == behind["id"]
        ]
        self.assertEqual(entry["detail"]["reason"], "handoff-pre-rebase")
        self.approve(303, {"P303.lean": "303\n"})
        self.controller.tick()
        self.assertEqual(len(self.controller._members(behind["id"])), 2)
        [later] = [
            b for b in self.controller.store.rows("batches", {"state": "open"}, order="id") if b["id"] > behind["id"]
        ]
        self.assertEqual([m["number"] for m in self.controller._members(later["id"])], [303], "the following batch")

    def test_no_handoff_seal_during_an_inference_hold(self):
        _, behind = self.next_and_behind({"P301.lean": "301\n"})
        now = self.clock()
        self.controller._set_state(
            "inference_hold",
            {
                "since": now,
                "last_error": "t",
                "last_report_at": now,
                "reports": 3,
                "attempts": 0,
                "next_retry_at": now + 10**6,
                "reporter": "worker-3",
            },
        )
        self.controller._seal_for_handoff(self.row(behind), self.head(), now)
        self.assertFalse(self.row(behind)["sealed"])
        self.controller._set_state("inference_hold", None)
        self.controller._seal_for_handoff(self.row(behind), self.head(), now)
        self.assertTrue(self.row(behind)["sealed"])

    def test_a_resolution_onto_an_earlier_tip_of_the_head_is_left_to_the_head_round_rule(self):
        _, resolving = self.handoff_with_a_resolution_onto_the_old_chain()
        head = self.head()
        earlier = [r["tip"] for r in self.controller.store.rows("batch_tips", {"batch_id": head["id"]})]
        earlier = [tip for tip in earlier if tip != head["tip"]]
        self.assertTrue(earlier, "the head has an earlier recorded tip")
        task = dict(self.controller.store.row("tasks", {"id": resolving.task_id}), onto=earlier[0])
        self.assertFalse(self.controller._handoff_supersedes([task], head, self.clock()))
        moved = dict(task, onto="f" * 40)
        self.assertTrue(self.controller._handoff_supersedes([moved], head, self.clock()))

    def test_an_older_resolution_onto_the_old_chain_is_still_waited_for(self):
        self.controller.set_setting("pre_rebase_takeover_seconds", 0, "t")  # every claim counts as old
        behind, resolving = self.handoff_with_a_resolution_onto_the_old_chain()
        self.controller.tick()
        self.assertEqual(self.controller.store.row("tasks", {"id": resolving.task_id})["state"], "open")
        self.assertIn(str(resolving.task_id), self.controller._state("emergency_preserved"))

    def test_off_the_handoff_waits_for_the_resolution_and_takes_insertions(self):
        self.controller.set_setting("pre_rebase_handoff_enabled", False, "t")
        behind, resolving = self.handoff_with_a_resolution_onto_the_old_chain()
        self.controller.tick()
        self.assertEqual(self.controller.store.row("tasks", {"id": resolving.task_id})["state"], "open")
        self.assertFalse(self.row(behind)["sealed"])

    def assert_retired(self, behind, task_id):
        task = self.controller.store.row("tasks", {"id": task_id})
        self.assertEqual((task["state"], task["resolution"]), ("superseded", "behind-next-gone"))
        self.assertEqual(self.controller._active_claims(behind["id"]), [])
        self.assertNotIn(str(task_id), self.controller._state("emergency_preserved") or {})
        [entry] = [
            e
            for e in self.controller.store.journal_entries("pre-rebase-discarded")
            if e["batch_id"] == behind["id"] and e["detail"]["reason"] == "behind-next-gone"
        ]
        self.assertEqual(entry["detail"]["tasks_superseded"], 1)
        record = self.controller._state(f"behind_next:{behind['id']}")
        # The batch may be pre-rebased afresh in the same pass (a rebuilt head can rebuild the same tip).
        self.assertTrue(record is None or record["onto"] == self.row(behind)["pre_rebase_onto"])

    def test_when_the_chain_ahead_is_thrown_away_even_preserved_work_behind_it_goes(self):
        """The chain ahead moves (kept and preserved), then is discarded (a head rebuild): the claimed
        resolution behind it is superseded, its claim released and its preservation dropped."""
        ahead, behind = self.next_and_behind({"P201.lean": "301's version\n"})
        self.controller.claim_task("worker-1", "admin-worker")  # the next batch's preparation
        resolving = self.resolver("worker-2").claim(self.controller)
        self.assertEqual(resolving.kind, "pre_rebase")
        moved = "f" * 40
        with mock.patch.object(self.controller, "_overlap_onto", return_value=moved):
            self.controller._supersede_stale_pre_rebase(self.clock())  # the chain ahead moved: preserved
        self.assertIn(str(resolving.task_id), self.controller._state("emergency_preserved"))
        self.assertTrue(self.controller.rebuild_head(PROJECT, "kim")["rebuilt"])
        self.controller.tick()
        self.assert_retired(behind, resolving.task_id)

    def test_turning_the_overlap_off_retires_it_so_the_batch_behind_is_not_stranded(self):
        _, behind = self.next_and_behind({"P201.lean": "301's version\n"})
        [task] = self.open_tasks_of(behind)
        self.controller.set_setting("pre_rebase_overlap_enabled", False, "t")
        self.controller.tick()
        self.assert_retired(behind, task["id"])
        self.assertEqual(self.row(behind)["pre_rebase_state"], "", "free for own-base preparation again")

    def test_the_pre_rebase_is_kept_when_the_next_batch_becomes_the_head(self):
        ahead, behind = self.next_and_behind({"P301.lean": "301\n"})
        preparing = self.controller.claim_task("worker-1", "admin-worker")
        self.controller.release_task(preparing.task_id, preparing.claim_token, "prepared_clean")
        self.land_head()
        self.assertEqual(self.head()["id"], ahead["id"])
        self.controller.tick()
        self.assertEqual(self.row(behind)["pre_rebase_onto"], self.head()["tip"])
        self.assertIsNone(self.controller._state(f"behind_next:{behind['id']}"), "handed over")
        self.assertEqual(
            [e for e in self.controller.store.journal_entries("pre-rebase-discarded") if e["batch_id"] == behind["id"]],
            [],
        )


class RebaseInTheStackingGap(PreRebasedCase):
    """Batch 1929: stacked on the next batch (1928), whose pre-rebase was redone when the head's (1927's)
    repair changed its tip. In that gap 1929 got a rebase onto `main` (task 3094), which then blocked
    its pre-rebase onto 1928 for 9 h 23 min, while 1927 and 1928 landed."""

    def setUp(self):
        super().setUp()
        self.controller.set_setting("repair_concurrency", 3, "t")
        self.controller.set_setting("background_start_limit", 3, "t")
        self.controller.set_setting("open_batch_limit", 4, "t")
        self.controller.set_setting("prepare_min_members", 1, "t")
        self.controller.set_setting("sealed_successor_min_members", 1, "t")
        # Conflicts only, so that no preparation of a pre-rebased chain runs beside them.
        self.controller.set_setting("prepare_pre_rebased", False, "t")
        for name in ("_head_tip_verified", "_head_tip_preparable"):
            patcher = mock.patch.object(self.controller, name, return_value=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tasks(self, batch, kind, state="open"):
        return self.controller.store.rows("tasks", {"batch_id": batch["id"], "kind": kind, "state": state}, order="id")

    def resolve(self, batch, text):
        """A worker resolves the task on offer, `batch`'s, leaving `text` on the line every batch edits."""
        [member] = self.controller._members(batch["id"])
        agent = ScriptedAgent(
            "resolver",
            "admin-worker",
            self.repo,
            self.root / "resolver",
            lambda _: {member["source_pr"]: Resolution({"Shared.lean": text}, explanation="Kept both.")},
        )
        task = agent.claim(self.controller)
        self.assertEqual(task.batch_id, batch["id"])
        adoption = self.controller.submit_task(task.task_id, task.claim_token, agent.produce(task))
        self.assertTrue(adoption.accepted, adoption)
        return task

    def stacked(self):
        """`(head, ahead, behind)`, one member each and conflicting with one another: the head on CI, the
        next batch pre-rebased onto it, and the batch behind, on a base `main` has moved past, stacked on
        the next batch."""
        self.controller.set_setting("prepare_open_batches", False, "t")  # off until the stack stands
        for number in (101, 1927, 1928, 1929):
            self.approve(number, {"Shared.lean": f"{number}\n"})
            self.controller.tick()
        batches = self.controller.store.rows("batches", {"state": "open"}, order="id")
        self.assertEqual(len(batches), 3)
        self.resolve(batches[0], "101 1927\n")
        self.land_head()
        head, ahead, behind = map(self.row, batches)
        self.assertEqual((head["state"], ahead["state"], behind["state"]), ("head", "open", "open"))
        self.controller.tick()
        self.resolve(ahead, "101 1927 1928\n")
        self.controller.tick()
        self.resolve(behind, "101 1927 1928 1929\n")
        self.assertEqual(self.row(behind)["pre_rebase_onto"], self.row(ahead)["pre_rebase_tip"])
        self.assertNotEqual(behind["base"], self.controller._canonical)
        self.controller.set_setting("prepare_open_batches", True, "t")
        return head, ahead, behind

    def fail_head(self):
        boom = [{"kind": "compiler", "module": "M.lean", "message": "boom"}]
        self.github.runs[-1].verdict, self.github.runs[-1].diagnostics = "fail", boom
        self.github.complete_runs()
        self.controller.handle_event("status", {"sha": self.github.runs[-1].head_sha, "context": "build"})
        return self.controller.tick()

    def gap(self):
        """`(ahead, behind)` once the head failed CI and its repair changed its tip: the next
        batch's pre-rebase is being redone, so the batch behind lost its place in the stack."""
        head, ahead, behind = self.stacked()
        self.fail_head()
        self.assertEqual(self.resolve(head, "101 1927 repaired\n").kind, "repair")
        reasons = self.controller.tick() + self.controller.tick()
        [redone] = self.tasks(ahead, "pre_rebase")
        self.assertEqual(redone["onto"], self.head()["tip"])
        self.assertEqual((self.row(behind)["pre_rebase_state"], self.tasks(behind, "pre_rebase")), ("", []))
        self.assertIsNone(self.controller._pre_rebase_blocked(self.head()), "the repaired head is on CI")
        self.assertIn(self.hold(ahead, behind), reasons)
        return ahead, behind

    def hold(self, ahead, behind):
        return f"open batch {behind['id']}: no rebase onto main; it waits to stack on batch {ahead['id']}"

    def test_replay_of_1929(self):
        ahead, behind = self.gap()
        self.assertEqual(self.tasks(behind, "rebase_conflict"), [], "task 3094 is not created")
        self.resolve(ahead, "101 1927 repaired 1928\n")
        self.controller.tick()
        [stacked] = self.tasks(behind, "pre_rebase")
        self.assertEqual(stacked["onto"], self.row(ahead)["pre_rebase_tip"], "stacked again at once")

    def test_the_hold_ends_when_the_head_fails_ci(self):
        """Decision 153: the head's repair may take hours, and a rebase onto `main` is useful meanwhile."""
        _, behind = self.gap()
        self.assertEqual(self.tasks(behind, "rebase_conflict"), [])
        self.fail_head()
        [task] = self.tasks(behind, "rebase_conflict")
        self.assertEqual(task["onto"], self.controller._canonical)

    def test_the_hold_covers_a_repaired_head_that_is_not_dispatched_yet(self):
        """Its new tip has no CI attempt, so the next batch cannot be pre-rebased yet, and it was dispatched
        before its repair, so this is no handoff window either."""
        head, ahead, behind = self.stacked()
        self.fail_head()
        self.controller.set_setting("publication_enabled", False, "t")  # holds the dispatch
        self.resolve(head, "101 1927 repaired\n")
        reasons = self.controller.tick() + self.controller.tick()
        self.assertIn("is not dispatched", self.controller._pre_rebase_blocked(self.head()))
        self.assertFalse(self.controller._handoff_window(self.head()))
        self.assertEqual(self.row(behind)["pre_rebase_state"], "")
        self.assertEqual(self.tasks(behind, "rebase_conflict"), [])
        self.assertIn(self.hold(ahead, behind), reasons)

    def small_next_batch(self):
        """The next batch stays unsealed, so nothing stacks on it however long the head's CI runs."""
        self.controller.set_setting("sealed_successor_min_members", 100, "t")
        self.controller.set_setting("pre_rebase_handoff_enabled", False, "t")
        self.controller.set_setting("prepare_open_batches", False, "t")
        for number in (101, 1927, 1928, 1929):
            self.approve(number, {"Shared.lean": f"{number}\n"})
            self.controller.tick()
        first, ahead, behind = self.controller.store.rows("batches", {"state": "open"}, order="id")
        self.resolve(first, "101 1927\n")
        self.land_head()
        self.controller.tick()
        self.resolve(ahead, "101 1927 1928\n")
        self.controller.set_setting("prepare_open_batches", True, "t")
        self.assertIn(self.hold(ahead, behind), self.controller.tick())
        self.assertEqual((self.row(ahead)["sealed"], self.row(ahead)["pre_rebase_state"]), (0, "adopted"))
        self.assertEqual(self.controller.store.rows("tasks", {"batch_id": behind["id"], "state": "open"}), [])
        return ahead, behind

    def test_behind_a_small_unsealed_batch_the_hold_ends_when_the_head_fails(self):
        _, behind = self.small_next_batch()
        self.fail_head()
        self.assertEqual(len(self.tasks(behind, "rebase_conflict")), 1)

    def test_behind_a_small_unsealed_batch_the_hold_ends_when_the_head_lands(self):
        ahead, behind = self.small_next_batch()
        self.land_head()
        self.controller.tick()
        self.assertEqual(self.head()["id"], ahead["id"])
        [task] = self.tasks(behind, "pre_rebase")
        self.assertEqual(task["onto"], self.head()["tip"], "now the next batch, rebased onto the head")

    def test_a_batch_already_on_main_is_not_held(self):
        _, behind = self.gap()
        self.controller.store.update("batches", {"id": behind["id"]}, base=self.controller._canonical)
        self.controller.tick()
        self.assertEqual(len(self.tasks(behind, "prepare")), 1, "prepared on its own base as before")

    def test_with_no_head_the_handoff_window_holds_it_instead(self):
        ahead, behind = self.gap()
        with mock.patch.object(self.controller, "_head", return_value=None):
            self.controller._reasons = []
            self.controller._prepare_open_batches(self.clock())
        self.assertNotIn(self.hold(ahead, behind), self.controller._reasons)
        self.assertTrue(any("(handoff window)" in reason for reason in self.controller._reasons))
        self.assertEqual(self.tasks(behind, "rebase_conflict"), [])

    def test_there_is_no_hold_with_the_overlap_off(self):
        """Nothing stacks the batch behind then, so it is not kept waiting for that."""
        _, behind = self.gap()
        self.assertEqual(self.tasks(behind, "rebase_conflict"), [])
        self.controller.set_setting("pre_rebase_overlap_enabled", False, "t")
        self.controller.tick()
        self.assertEqual(len(self.tasks(behind, "rebase_conflict")), 1)

    def test_an_old_rebase_onto_main_gives_way_once_the_head_lands(self):
        """Task 3094 itself, had it been created: too old to be taken over when 1928's pre-rebase was
        ready, and superseded when 1927 landed rather than after 1928 had landed too."""
        ahead, behind = self.gap()
        main = self.controller._canonical
        task_id = self.controller._create_task(self.row(behind), "rebase_conflict", main, [], self.clock())
        self.controller.set_setting("prepare_pre_rebased", True, "t")
        claimed = self.controller.claim_task("worker-1", "admin-worker")
        self.assertEqual(claimed.task_id, task_id)
        for _ in range(3):
            self.clock.advance(600)
            self.controller.renew_task(claimed.task_id, claimed.claim_token)
        self.resolve(ahead, "101 1927 repaired 1928\n")
        self.controller.tick()
        self.assertEqual(self.tasks(behind, "pre_rebase"), [], "`main` has not moved: the old claim runs on")
        preparing = self.controller.claim_task("worker-2", "admin-worker")
        self.assertEqual((preparing.kind, preparing.batch_id), ("prepare", ahead["id"]))
        self.land_head()
        self.assertIsNone(self.head(), "the next batch is still being prepared")
        self.assertNotEqual(self.controller._canonical, main)
        task = self.controller.store.row("tasks", {"id": task_id})
        self.assertEqual((task["state"], task["resolution"]), ("superseded", "pre-rebase-first"))
        [stacked] = self.tasks(behind, "pre_rebase")
        self.assertEqual(stacked["onto"], self.row(ahead)["pre_rebase_tip"])


class PrepareOnUncheckedLaneTip(PreRebasedCase):
    """Decision 299 C: the next batch may be prepared on a control-file lane head's unchecked tip, a
    lane-only exception to decision 174; any other head still needs a verified tip."""

    def activate_lane(self):
        """An active lane needs mixed sources; these cases are about the head's tip, so once the head
        and the next batch are set up the lane is reported active and its insertion pass (which needs
        mixed sources) is left out."""
        for name, value in (("_control_lane_active", True), ("_control_lane_insertion", None)):
            patcher = mock.patch.object(self.controller, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def lane_head(self):
        """The head made a control-file lane batch; its tip is not verified."""
        batch = self.open_batch()
        self.activate_lane()
        head = self.head()
        self.controller.store.update("batches", {"id": head["id"]}, lane="control")
        for member in self.controller._active_members(head):  # its members are control-file changes
            row = self.controller.store.row("inputs", {"id": member["input_id"]})
            evidence = {**loads(row["evidence"], {}), CONTROL_EVIDENCE: True}
            self.controller.store.update("inputs", {"id": row["id"]}, evidence=json.dumps(evidence))
        self.assertFalse(self.controller._head_tip_verified(self.head()))
        self.controller.tick()
        return self.row(batch), self.head()

    def fail_head(self):
        run = self.github.runs[-1]
        self.assertEqual(run.head_sha, self.head()["tip"])
        run.verdict, run.diagnostics = "fail", [{"kind": "compiler", "module": "A.lean", "message": "boom"}]
        self.github.complete_runs()
        self.controller.handle_event("status", {"sha": run.head_sha, "context": "build"})
        self.controller.tick()

    def test_a_non_lane_head_still_needs_a_verified_tip(self):
        batch = self.open_batch()
        self.activate_lane()
        head = self.head()
        self.controller.tick()
        self.assertEqual(self.pre_rebased_tasks(), [])
        self.assertEqual(
            self.controller._pre_rebased_prepare_blocked(self.row(batch)),
            f"head {head['id']}'s tip {head['tip'][:12]} has not passed its own verification",
        )
        self.assertEqual(self.controller.store.journal_entries("prepare-on-unchecked-lane-tip"), [])

    def test_the_lane_exception_needs_an_active_lane(self):
        batch = self.open_batch()
        self.controller.store.update("batches", {"id": self.head()["id"]}, lane="control")
        with mock.patch.object(self.controller, "_control_lane_active", return_value=False):
            self.controller.tick()
            self.assertEqual(self.pre_rebased_tasks(), [])
            self.assertIsNotNone(self.controller._pre_rebased_prepare_blocked(self.row(batch)))

    def test_the_next_batch_is_prepared_on_a_lane_tip_and_seals_checked_when_the_lane_lands(self):
        batch, head = self.lane_head()
        [task] = self.pre_rebased_tasks()
        self.assertEqual((task["batch_id"], task["onto"]), (batch["id"], head["tip"]))
        [entry] = self.controller.store.journal_entries("prepare-on-unchecked-lane-tip")
        self.assertEqual(
            (entry["batch_id"], entry["detail"]["task_id"], entry["detail"]["lane_head"]),
            (batch["id"], task["id"], head["id"]),
        )
        self.assertEqual(self.controller.status()["counters"]["prepares_on_unchecked_lane_tip"], 1)
        self.assertEqual(self.preparation()["unchecked_lane_tip"], head["id"])
        claimed = self.controller.claim_task("worker-1", "admin-worker")
        self.assertEqual((claimed.kind, claimed.task_id), ("prepare", task["id"]))
        self.controller.release_task(claimed.task_id, claimed.claim_token, "prepared_clean")
        prepared = self.controller.store.journal_entries("prepared")[-1]
        self.assertEqual(prepared["detail"]["unchecked_lane_tip"], head["id"])
        self.assertEqual(self.row(batch)["pre_rebase_verified"], batch["pre_rebase_tip"])
        self.land_head()
        sealed = self.head()
        self.assertEqual((sealed["id"], sealed["tip"]), (batch["id"], batch["pre_rebase_tip"]))
        self.assertTrue(self.controller._head_tip_verified(sealed), "sealed as the tip its worker verified")

    def prepared_on_lane_tip(self):
        batch, head = self.lane_head()
        claimed = self.controller.claim_task("worker-1", "admin-worker")
        self.controller.release_task(claimed.task_id, claimed.claim_token, "prepared_clean")
        self.assertEqual(self.row(batch)["pre_rebase_prepared"], batch["pre_rebase_tip"])
        self.assertEqual(self.controller._state("unchecked_lane_tips"), {head["tip"]: head["id"]})
        return batch, head

    def test_work_on_a_lane_tip_is_dropped_when_the_lane_stops_qualifying_before_it_lands(self):
        """The lane is turned off (or an emergency takes the lane head out) before its CI verdict: the
        preparation on its unchecked tip is discarded, and its seal would not adopt it either."""
        batch, head = self.prepared_on_lane_tip()
        with mock.patch.object(self.controller, "_control_lane_active", return_value=False):
            self.assertTrue(self.controller._lane_dependency_broken(head["tip"]))
            self.controller._discard_unverified_pre_rebase(self.clock())
        [discarded] = [
            e for e in self.controller.store.journal_entries("pre-rebase-discarded") if e["batch_id"] == batch["id"]
        ]
        self.assertEqual(discarded["detail"]["reason"], "lane-not-landed")
        row = self.row(batch)
        self.assertEqual((row["pre_rebase_prepared"], row["pre_rebase_verified"]), (None, None))

    def test_a_lane_batch_with_an_ordinary_member_gets_no_exception(self):
        batch = self.open_batch()
        self.activate_lane()
        head = self.head()
        self.controller.store.update("batches", {"id": head["id"]}, lane="control")
        self.assertFalse(self.controller._unchecked_lane_tip(self.head()), "101 is not a control-file change")
        self.controller.tick()
        self.assertEqual(self.pre_rebased_tasks(), [])
        self.assertIsNotNone(self.controller._pre_rebased_prepare_blocked(self.row(batch)))

    def test_a_seal_never_adopts_a_pre_rebase_made_on_a_failed_tip(self):
        """Even before the cleanup has run: the seal itself checks the parent."""
        batch, head = self.prepared_on_lane_tip()
        attempt = self.controller._current_attempt(head)
        self.controller.store.update("ci_attempts", {"id": attempt["id"]}, outcome="source-failure")
        sealing = dict(self.row(batch), state="head")
        self.assertFalse(self.controller._seal_from_pre_rebase(sealing, head["tip"], self.clock()))
        [unused] = self.controller.store.journal_entries("pre-rebase-unused")
        self.assertEqual(unused["detail"]["reason"], "parent-not-good")

    def test_when_the_lane_head_fails_the_preparation_on_its_tip_is_discarded(self):
        batch, head = self.lane_head()
        agent = ScriptedAgent(
            "worker-1",
            "admin-worker",
            self.repo,
            self.root / "worker-1",
            lambda _: {f"{PROJECT}#202": Resolution({"P202.lean": "202 fixed\n"}, explanation="Fixed.")},
            verified=True,
        )
        self.assertTrue(agent.run(self.controller).accepted)
        self.assertEqual(
            self.controller.store.journal_entries("pre-rebase-prepared")[-1]["detail"]["unchecked_lane_tip"], head["id"]
        )
        self.assertEqual(self.row(batch)["pre_rebase_state"], "adopted")
        self.fail_head()
        [discarded] = [
            e for e in self.controller.store.journal_entries("pre-rebase-discarded") if e["batch_id"] == batch["id"]
        ]
        self.assertEqual((discarded["detail"]["reason"], discarded["detail"]["onto"]), ("head-failed", head["tip"]))
        self.assertFalse(self.controller._unchecked_lane_tip(self.head()), "a failed lane tip is no exception")
        self.assertEqual(self.pre_rebased_tasks(), [])


class LaneAfterPreparedSuccessor(PreRebasedCase):
    """Decision 330 B: when the head lands, a control-file lane batch lets the next ordinary batch go
    first if that batch's preparation on `main` is finished or claimed, and goes right after it."""

    def activate_lane(self):
        """As in `PrepareOnUncheckedLaneTip`: the lane is reported active once the ordinary batches are
        set up, and its insertion pass (which needs mixed sources) is left out."""
        for name, value in (("_control_lane_active", True), ("_control_lane_insertion", None)):
            patcher = mock.patch.object(self.controller, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def open_lane(self, number=401):
        """A lane batch on the canonical commit holding control-file PR `number`."""
        self.activate_lane()
        self.approve(number, {"scripts/control.py": f"{number}\n"})
        row = self.controller.input_for(PROJECT, number)
        evidence = {**loads(row["evidence"], {}), CONTROL_EVIDENCE: True}
        self.controller.store.update("inputs", {"id": row["id"]}, evidence=json.dumps(evidence), no_repair=1)
        with self.controller._lock:
            lane = self.controller._create_open_batch(self.repo.main_sha(), self.clock())
            self.controller.store.update("batches", {"id": lane["id"]}, lane="control")
            lane = self.row(lane)
            self.assertTrue(self.controller._probe(self.controller.input_for(PROJECT, number), lane, self.clock()))
        lane = self.row(lane)
        self.assertEqual(self.controller._lane_ready()["id"], lane["id"])
        return lane

    def claimed_preparation(self):
        """B (201, 202) is pre-rebased onto the verified head's tip and a worker claims its preparation."""
        batch = self.open_batch()
        self.verify_head()
        self.controller.tick()
        claimed = self.controller.claim_task("worker-1", "admin-worker")
        self.assertEqual((claimed.kind, claimed.onto), ("prepare", self.head()["tip"]))
        self.assertIn("pre_rebased", claimed.extra)
        return batch, claimed

    def test_the_lane_goes_after_a_prepared_successor_and_then_next(self):
        batch, claimed = self.claimed_preparation()
        self.controller.release_task(claimed.task_id, claimed.claim_token, "prepared_clean")
        lane = self.open_lane()
        ahead = self.head()
        self.land_head()
        head = self.head()
        self.assertEqual(head["id"], batch["id"], "the prepared batch keeps its turn")
        self.assertEqual(head["verified_tip"], head["tip"], "sealed as the tip its worker verified")
        self.assertEqual(self.row(lane)["state"], "open")
        [entry] = self.controller.store.journal_entries("control-lane-yielded")
        self.assertEqual((entry["batch_id"], entry["detail"]["to"]), (lane["id"], batch["id"]))
        self.assertEqual(self.controller._state("control_lane_yielded"), {"lane": lane["id"], "to": batch["id"]})
        self.assertEqual(self.controller.status()["counters"]["control_lane_yields"], 1)
        self.assertNotEqual(head["id"], ahead["id"])
        # The batch behind is not prepared on the new head's tip, which the lane would discard in turn.
        self.ordinary(301, 302)
        self.controller.tick()
        behind = self.controller.store.row("batches", {"state": "open", "lane": ""}, order="id DESC")
        self.assertEqual(
            self.controller._pre_rebased_prepare_blocked(self.row(behind)),
            f"control-file lane batch {lane['id']} goes after head {head['id']}",
        )
        self.assertEqual([t for t in self.pre_rebased_tasks() if t["batch_id"] == behind["id"]], [])
        # It yields once: a preparation finished on `main` behind it would not hold it again.
        canonical = self.controller._canonical
        self.controller.store.update(
            "batches",
            {"id": behind["id"]},
            pre_rebase_state="clean",
            pre_rebase_onto=canonical,
            pre_rebase_tip=behind["tip"],
            pre_rebase_prepared=behind["tip"],
        )
        self.assertIsNone(self.controller._lane_yields_to(self.row(lane)))
        self.controller.store.update("batches", {"id": behind["id"]}, pre_rebase_state="", pre_rebase_prepared=None)
        self.land_head()
        self.assertEqual(self.head()["id"], lane["id"], "the lane goes next")
        self.assertIsNone(self.controller._state("control_lane_yielded"))
        self.assertEqual(len(self.controller.store.journal_entries("control-lane-yielded")), 1)

    def ordinary(self, *numbers):
        """Approve `numbers` as ordinary (classified as no control-file change) PRs."""
        for number in numbers:
            self.approve(number, {f"P{number}.lean": f"{number}\n"})
            row = self.controller.input_for(PROJECT, number)
            evidence = {**loads(row["evidence"], {}), CONTROL_EVIDENCE: False}
            self.controller.store.update("inputs", {"id": row["id"]}, evidence=json.dumps(evidence))

    def test_an_emergency_head_after_the_yield_does_not_let_the_batch_behind_prepare(self):
        batch, claimed = self.claimed_preparation()
        self.controller.release_task(claimed.task_id, claimed.claim_token, "prepared_clean")
        lane = self.open_lane()
        self.land_head()
        self.assertEqual(self.head()["id"], batch["id"])
        self.ordinary(301, 302)
        self.controller.tick()
        behind = self.controller.store.row("batches", {"state": "open", "lane": ""}, order="id DESC")
        self.controller.set_setting("emergency_enabled", True, "t")
        self.approve(501, {"E501.lean": "501\n"})
        self.assertTrue(self.controller.request_emergency(PROJECT, 501, "admin-worker", surface="test")["accepted"])
        self.controller.tick()
        self.land_head()
        emergency = self.head()
        self.assertEqual(emergency["urgent"], 2, self.controller._reasons)
        self.verify_head()
        self.controller.tick()
        self.assertEqual(
            self.controller._pre_rebased_prepare_blocked(self.row(behind)),
            f"control-file lane batch {lane['id']} goes after head {emergency['id']}",
        )
        self.assertEqual([t for t in self.pre_rebased_tasks() if t["batch_id"] == behind["id"]], [])
        self.land_head()
        self.assertEqual(self.head()["id"], lane["id"], "the lane goes next after the emergency batch")

    def test_a_batch_prepared_on_its_own_base_on_main_holds_the_lane(self):
        batch = self.open_batch()
        lane = self.open_lane()
        batch = self.row(batch)
        self.assertEqual((batch["base"], batch["prepared_version"]), (self.controller._canonical, batch["version"]))
        self.assertEqual(self.controller._lane_yields_to(lane)["id"], batch["id"])
        self.controller.store.update("batches", {"id": batch["id"]}, prepared_version=None)
        self.assertIsNone(self.controller._lane_yields_to(lane))

    def test_the_yield_is_recorded_with_the_seal_or_not_at_all(self):
        batch, claimed = self.claimed_preparation()
        self.controller.release_task(claimed.task_id, claimed.claim_token, "prepared_clean")
        lane = self.open_lane()
        ahead = self.head()
        with mock.patch.object(self.controller, "_record_lane_yield", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.land_head()
        self.assertEqual(self.row(batch)["state"], "open", "the seal was rolled back with the yield")
        self.assertEqual(self.controller.store.row("batches", {"id": ahead["id"]})["state"], "landed")
        self.controller.tick()
        self.assertEqual(self.head()["id"], batch["id"])
        self.assertEqual(self.controller._state("control_lane_yielded"), {"lane": lane["id"], "to": batch["id"]})

    def test_the_lane_waits_for_a_claimed_preparation(self):
        batch, claimed = self.claimed_preparation()
        lane = self.open_lane()
        self.land_head()
        self.assertIsNone(self.head(), "the claimed batch waits for its worker; the lane does not take the slot")
        self.assertIn(
            f"control-file lane batch {lane['id']} goes after open batch {batch['id']}, "
            f"whose preparation on main it would discard",
            self.controller._reasons,
        )
        self.assertEqual(self.controller.store.journal_entries("emergency-preserved"), [])
        self.controller.release_task(claimed.task_id, claimed.claim_token, "prepared_clean")
        self.controller.tick()
        self.assertEqual(self.head()["id"], batch["id"])
        [entry] = self.controller.store.journal_entries("control-lane-yielded")
        self.assertEqual(entry["detail"]["to"], batch["id"])

    def test_the_lane_goes_first_when_the_successor_has_no_preparation(self):
        batch = self.open_batch()  # the head's tip is not verified: nothing is prepared on it
        lane = self.open_lane()
        self.land_head()
        self.assertEqual(self.head()["id"], lane["id"])
        self.assertEqual(self.row(batch)["state"], "open")
        self.assertEqual(self.controller.store.journal_entries("control-lane-yielded"), [])

    def test_an_unclaimed_preparation_does_not_hold_the_lane(self):
        batch = self.open_batch()
        self.verify_head()
        self.controller.tick()
        [task] = self.pre_rebased_tasks()
        lane = self.open_lane()
        self.land_head()
        self.assertEqual(self.head()["id"], lane["id"])
        self.assertEqual(self.controller.store.journal_entries("control-lane-yielded"), [])
        self.assertEqual(self.row(batch)["state"], "open")
        self.assertEqual(self.controller._active_claims(batch["id"], task_id=task["id"]), [])

    def test_turning_the_yield_off_lets_the_lane_overtake_a_prepared_successor(self):
        batch, claimed = self.claimed_preparation()
        self.controller.release_task(claimed.task_id, claimed.claim_token, "prepared_clean")
        lane = self.open_lane()
        self.controller.set_setting("control_lane_yields_to_prepared", False, "operator")
        self.land_head()
        self.assertEqual(self.head()["id"], lane["id"], "the override restores the old order")
        self.assertEqual(self.row(batch)["state"], "open")
        self.assertEqual(self.controller.store.journal_entries("control-lane-yielded"), [])


class ParallelHeadCheck(PreRebasedCase):
    """Decision 174, step 4 (decision 172's A): a head dispatched to staging on a tip no worker verified
    is verified locally at the same time; a clean check makes the tip known-good, errors are repaired
    and the repaired tip replaces the running staging run."""

    def checks(self, state="open"):
        return [
            t
            for t in self.controller.store.rows("tasks", {"kind": "repair", "state": state}, order="id")
            if any(d.get("kind") == "parallel_check" for d in loads(t["diagnostics"], []))
        ]

    def dispatched(self):
        batch = self.open_batch()
        self.assertFalse(DEFAULT_SETTINGS["parallel_check_enabled"], "an operator turns it on")
        self.controller.set_setting("parallel_check_enabled", True, "t")
        self.controller.tick()
        head = self.head()
        [check] = self.checks()
        self.assertEqual((check["batch_id"], check["tip"], check["base"]), (head["id"], head["tip"], head["base"]))
        self.assertEqual(check["ci_attempt_id"], self.controller._current_attempt(head)["id"])
        return batch, head, check

    def test_an_unverified_head_is_checked_while_staging_runs_and_a_clean_check_makes_it_known_good(self):
        batch, head, check = self.dispatched()
        self.assertIsNone(self.controller._pre_rebase_blocked(head), "the check does not hold the pre-rebase back")
        self.assertEqual(self.pre_rebased_tasks(), [], "the next batch waits for the check")
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.assertEqual((task.kind, task.task_id), ("repair", check["id"]))
        self.assertTrue(next(d for d in task.diagnostics if d["kind"] == "parallel_check")["proactive"])
        notes = json.dumps({"local_verification": {"tip": task.tip, "checks_passed": True}})
        result = self.controller.submit_task(task.task_id, task.claim_token, task.tip, worker_notes=notes)
        self.assertTrue(result.accepted, result)
        row = self.controller.store.row("tasks", {"id": check["id"]})
        self.assertEqual((row["state"], row["resolution"]), ("submitted", "parallel-check-clean"))
        self.assertEqual((self.head()["version"], self.head()["verified_tip"]), (head["version"], head["tip"]))
        self.assertEqual(len(self.github.runs), 1, "the running staging run is kept")
        self.controller.tick()
        [prepare] = self.pre_rebased_tasks()
        self.assertEqual(prepare["onto"], head["tip"], "the next batch is prepared on the checked tip")
        self.controller.tick()
        self.assertEqual(len(self.checks("open")), 0, "one check per head version")

    def test_an_unverified_clean_result_does_not_make_the_tip_known_good(self):
        _, head, _ = self.dispatched()
        task = self.controller.claim_task("worker-1", "admin-worker")
        notes = json.dumps({"local_verification": {"tip": task.tip, "checks_passed": False}})
        self.assertTrue(
            self.controller.submit_task(task.task_id, task.claim_token, task.tip, worker_notes=notes).accepted
        )
        self.assertIsNone(self.head()["verified_tip"])
        self.controller.tick()
        self.assertEqual(self.pre_rebased_tasks(), [])

    def test_errors_are_repaired_and_the_repaired_tip_replaces_the_staging_run(self):
        _, head, check = self.dispatched()
        repair = ScriptedAgent(
            "checker",
            "admin-worker",
            self.repo,
            self.root / "checker",
            lambda _: {f"{PROJECT}#101": Resolution({"A.lean": "fixed\n"}, explanation="Fixed A.")},
            verified=True,
        )
        result = repair.run(self.controller)
        self.assertEqual(repair.tasks[0].task_id, check["id"])
        self.assertTrue(result.accepted, result)
        self.controller.tick()
        repaired = self.head()
        self.assertEqual((repaired["version"], repaired["verified_tip"]), (head["version"] + 1, result.tip))
        self.assertEqual(self.github.runs[-1].head_sha, result.tip, "the repaired tip is staged")
        first = self.controller.store.rows("ci_attempts", {"batch_id": head["id"]}, order="id")[0]
        self.assertEqual(first["outcome"], "superseded", "the running staging run was cancelled")
        self.assertEqual(self.checks(), [], "a known-good tip gets no check")

    def test_a_staging_failure_first_turns_the_check_into_the_repair(self):
        _, head, check = self.dispatched()
        task = self.controller.claim_task("worker-1", "admin-worker")
        run = self.github.runs[-1]
        run.verdict, run.diagnostics = "fail", [{"kind": "compiler", "module": "A.lean", "message": "boom"}]
        self.github.complete_runs()
        self.controller.handle_event("status", {"sha": run.head_sha, "context": "build"})
        self.controller.tick()
        row = self.controller.store.row("tasks", {"id": check["id"]})
        self.assertEqual(row["state"], "open")
        self.assertFalse(self.controller._prediction_task(row), "now the head's ordinary repair task")
        self.assertIn("boom", row["diagnostics"])
        result = self.controller.submit_task(task.task_id, task.claim_token, task.tip)
        self.assertFalse(result.accepted, "an unchanged chain cannot answer a source failure")

    def test_a_staging_pass_first_supersedes_the_check(self):
        _, head, check = self.dispatched()
        self.controller.claim_task("worker-1", "admin-worker")
        self.land_head()
        row = self.controller.store.row("tasks", {"id": check["id"]})
        self.assertEqual((row["state"], row["resolution"]), ("superseded", "prediction-ci-passed"))
        self.assertEqual(self.controller.store.row("batches", {"id": head["id"]})["state"], "landed")

    def test_a_released_check_is_not_offered_again(self):
        _, head, check = self.dispatched()
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.controller.release_task(task.task_id, task.claim_token, "agent_failed", "no progress")
        row = self.controller.store.row("tasks", {"id": check["id"]})
        self.assertEqual((row["state"], row["resolution"]), ("superseded", "parallel-check-released"))
        self.controller.tick()
        self.assertEqual(self.checks(), [])

    def test_a_claimed_check_gives_way_when_the_head_must_be_rebased(self):
        _, head, check = self.dispatched()
        self.controller.claim_task("worker-1", "admin-worker")
        runs = len(self.github.runs)
        self.repo.advance_main({"Z.lean": "z\n"})
        self.controller.tick()
        row = self.controller.store.row("tasks", {"id": check["id"]})
        self.assertEqual((row["state"], row["resolution"]), ("superseded", "head-rebasing"))
        for _ in range(3):
            self.controller.tick()
        rebased = self.head()
        self.assertNotEqual(rebased["tip"], head["tip"])
        stale = [r for r in self.github.runs[runs:] if r.head_sha == head["tip"]]
        self.assertEqual(stale, [], "the old tip is never dispatched again on its old base")
        [again] = self.checks()
        self.assertEqual(again["tip"], rebased["tip"], "the rebased tip gets its own check")

    def test_a_known_good_head_or_the_setting_off_gets_no_check(self):
        self.open_batch()  # the setting is off by default
        self.controller.tick()
        self.assertEqual(self.checks(), [])
        self.controller.set_setting("parallel_check_enabled", True, "t")
        self.verify_head()
        self.controller.tick()
        self.assertEqual(self.checks(), [])


class NextHeadPreparationPriority(ControllerCase):
    """Decision 174: the next head's preparation on the head's tip is offered ahead of later batches'
    own-base preparations, and takes the newest one's slot when the background slots are full."""

    def setUp(self):
        super().setUp()
        for name, value in (
            ("repair_concurrency", 3),
            ("background_start_limit", 3),
            ("open_batch_limit", 3),
            ("prepare_open_batches", False),  # the tasks below are created by hand
        ):
            self.controller.set_setting(name, value, "kim")
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        for number in (102, 103, 104):  # each conflicts with the open batches before it, not with the head
            self.approve(number, {"Shared.lean": f"line one\nline two by {number}\nline three\n"})
            self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        self.controller.store.update("batches", {"id": head["id"]}, verified_tip=head["tip"])
        self.successor, self.later, self.last = self.controller.store.rows("batches", {"state": "open"}, order="id")
        self.assertEqual(self.successor["pre_rebase_state"], "clean")

    def own_base(self, batch):
        return self.controller._create_task(batch, "prepare", batch["base"], [], self.clock())

    def next_heads(self):
        batch = self.controller.store.row("batches", {"id": self.successor["id"]})
        tip = batch["pre_rebase_tip"]
        self.controller._retain(self.controller.pre_rebased_ref(batch["id"], tip), tip)
        self.controller._drain_outbox(self.clock())  # published, as the pass that creates it does
        return self.controller._create_task(
            batch, "prepare", batch["pre_rebase_onto"], [], self.clock(), pre_rebased=(tip, batch["tip"])
        )

    def test_it_is_offered_before_older_own_base_preparations(self):
        self.own_base(self.later)
        self.clock.advance(1)
        self.own_base(self.last)
        self.clock.advance(1)
        self.next_heads()
        first = self.controller.claim_task("w1", "admin-worker")
        self.assertEqual(
            (first.kind, first.batch_id, "pre_rebased" in first.extra), ("prepare", self.successor["id"], True)
        )
        self.assertIsNone(
            self.controller.claim_task("w2", "admin-worker"), "no own-base preparation beside it (ref-563)"
        )
        self.controller.release_task(first.task_id, first.claim_token, "agent_failed", "failed")
        second = self.controller.claim_task("w2", "admin-worker")
        self.assertEqual((second.batch_id, "pre_rebased" in second.extra), (self.later["id"], False))

    def test_nothing_waits_in_its_place_while_its_ref_is_published(self):
        self.own_base(self.later)
        batch = self.controller.store.row("batches", {"id": self.successor["id"]})
        tip = batch["pre_rebase_tip"]
        self.controller._retain(self.controller.pre_rebased_ref(batch["id"], tip), tip)  # not pushed yet
        self.controller._create_task(
            batch, "prepare", batch["pre_rebase_onto"], [], self.clock(), pre_rebased=(tip, batch["tip"])
        )
        self.assertIsNone(self.controller.claim_task("w1", "admin-worker"), "no own-base preparation in its place")
        self.controller._drain_outbox(self.clock())
        first = self.controller.claim_task("w1", "admin-worker")
        self.assertEqual((first.batch_id, "pre_rebased" in first.extra), (self.successor["id"], True))

    def test_no_open_batchs_rebase_onto_main_is_offered_beside_it(self):
        rebase = self.controller._create_task(self.later, "rebase_conflict", self.later["base"], [], self.clock())
        self.next_heads()
        first = self.controller.claim_task("w1", "admin-worker")
        self.assertIn("pre_rebased", first.extra)
        self.assertIsNone(self.controller.claim_task("w2", "admin-worker"))
        self.controller.release_task(first.task_id, first.claim_token, "agent_failed", "failed")
        second = self.controller.claim_task("w2", "admin-worker")
        self.assertEqual((second.task_id, second.kind), (rebase, "rebase_conflict"))

    def own_base_tasks(self):
        return [
            t
            for t in self.controller.store.rows("tasks", {"state": "open", "kind": "prepare"})
            if not t["pre_rebase_source"]
        ]

    def test_no_own_base_preparation_is_created_while_the_next_heads_is_claimed(self):
        for name, value in (("prepare_open_batches", True), ("prepare_min_members", 1), ("prepare_quiet_seconds", 0)):
            self.controller.set_setting(name, value, "kim")
        self.next_heads()
        critical = self.controller.claim_task("w1", "admin-worker")
        self.assertIn("pre_rebased", critical.extra)
        reasons = self.controller.tick()
        self.assertEqual(self.own_base_tasks(), [])
        self.assertTrue(any(f"(task {critical.task_id}) is open" in reason for reason in reasons), reasons)
        self.controller.renew_task(critical.task_id, critical.claim_token)
        self.controller.release_task(critical.task_id, critical.claim_token, "agent_failed", "failed")
        self.controller.tick()
        self.assertTrue(self.own_base_tasks(), "created again once the claim ends")

    def test_it_takes_the_newest_later_preparations_slot(self):
        self.own_base(self.later)
        self.own_base(self.last)
        first = self.controller.claim_task("w1", "admin-worker")
        self.clock.advance(1)
        second = self.controller.claim_task("w2", "admin-worker")
        self.assertEqual({first.batch_id, second.batch_id}, {self.later["id"], self.last["id"]})
        self.next_heads()
        third = self.controller.claim_task("w3", "admin-worker")
        self.assertEqual((third.batch_id, "pre_rebased" in third.extra), (self.successor["id"], True))
        released = self.controller.store.row("tasks", {"id": second.task_id})
        self.assertEqual((released["state"], released["resolution"]), ("superseded", "pre-rebase-first"))
        self.assertEqual(self.controller.store.row("tasks", {"id": first.task_id})["state"], "open")
        self.assertEqual(len(self.controller._active_task_claims()), 2, "the claims did not grow")


class Holds(ControllerCase):
    def test_hold_starts_after_the_threshold_and_backs_off(self):
        threshold = self.controller.setting("inference_failure_threshold")
        for _ in range(threshold - 1):
            self.assertIsNone(self.controller.report_inference("w", False, "err"))
        self.assertIsNone(self.controller.inference_hold())
        hold = self.controller.report_inference("w", False, "quota")
        self.assertEqual((hold["since"], hold["last_error"], hold["attempts"]), (self.clock(), "quota", 0))
        first_retry = hold["next_retry_at"]
        self.assertEqual(first_retry, self.clock() + self.controller.setting("inference_hold_backoff_seconds"))
        hold = self.controller.report_inference("w", False, "again")
        self.assertEqual(
            hold["next_retry_at"], first_retry, "a report before the retry time does not extend the backoff"
        )
        self.clock.advance(first_retry - self.clock() + 1)
        hold = self.controller.report_inference("w", False, "still")
        self.assertEqual(hold["attempts"], 1)
        self.assertEqual(
            hold["next_retry_at"], self.clock() + 2 * self.controller.setting("inference_hold_backoff_seconds")
        )
        self.assertEqual(hold["last_error"], "still")
        self.assertEqual(self.controller.status()["inference_hold"]["reports"], threshold + 2)
        self.controller.report_inference("w", True)
        self.assertIsNone(self.controller.inference_hold())
        self.assertEqual(self.controller.status()["counters"], {"inference_holds": 1, "inference_holds_resolved": 1})
        # Failures start counting again from zero after a success.
        self.controller.report_inference("w", False, "err")
        self.assertIsNone(self.controller.inference_hold())


class StatusNotices(ControllerCase):
    """Decision 263 (b): one status comment per approved head, edited in place as it moves."""

    HUMAN = {"kind": "issue_comment", "actor_login": "kim-em", "command": "bors r+"}

    def notices(self, number=101):
        return [c for c in self.github.comments if c["number"] == number and c["marker"].startswith("status:")]

    def enable(self):
        self.controller.set_setting("status_notices_enabled", True, "test")

    def test_off_by_default(self):
        head = self.github.create_pr(101, {"A.lean": "a\n"})
        self.controller.approve(PROJECT, 101, head, "kim-em", 0, dict(self.HUMAN))
        self.controller.tick()
        self.assertEqual(self.notices(), [])

    def test_a_person_s_approval_is_acknowledged_then_followed_to_landing(self):
        self.enable()
        head = self.github.create_pr(101, {"A.lean": "a\n"})
        self.controller.approve(PROJECT, 101, head, "kim-em", 0, dict(self.HUMAN))
        self.controller._drain_outbox(self.clock())
        (notice,) = self.notices()
        self.assertEqual(notice["marker"], f"status:{PROJECT}#101:1")
        self.assertIn(f"kim-em approved `{head[:7]}` (`bors r+`). It waits for a staging batch.", notice["body"])
        self.assertNotIn("@", notice["body"])
        self.controller.tick()
        (notice,) = self.notices()
        self.assertIn(f"`{head[:7]}` is in staging batch 1 (1 pull request). It is being tested now.", notice["body"])
        moved = "f" * 40
        self.controller.handle_event(
            "pull_request",
            {"action": "synchronize", "number": 101, "pull_request": {"number": 101, "head": {"sha": moved}}},
        )
        self.controller._drain_outbox(self.clock())
        (notice,) = self.notices()
        self.assertIn(f"**The head is now `fffffff`, but batch 1 holds `{head[:7]}`.**", notice["body"])
        self.github.complete_runs()
        self.controller.handle_event("status", {"sha": self.github.runs[0].head_sha, "context": "build"})
        self.controller.tick()
        self.controller.tick()
        (notice,) = self.notices()
        self.assertTrue(notice["body"].startswith("**Merge queue (gerat):** landed in batch 1 as `"), notice["body"])

    def test_a_policy_approval_starts_at_insertion_and_a_withdrawal_before_then_is_silent(self):
        self.enable()
        head = self.github.create_pr(101, {"A.lean": "a\n"})
        self.controller.approve(PROJECT, 101, head, "policy", 0, {"kind": "admission_policy"})
        self.controller.unapprove(PROJECT, 101, "tauceti-queue policy")
        self.controller._drain_outbox(self.clock())
        self.assertEqual(self.notices(), [])

    def test_a_person_s_approval_withdrawn_by_a_push_says_so(self):
        self.enable()
        head = self.github.create_pr(101, {"A.lean": "a\n"})
        self.controller.approve(PROJECT, 101, head, "kim-em", 0, dict(self.HUMAN))
        self.controller.handle_event(
            "pull_request",
            {"action": "synchronize", "number": 101, "pull_request": {"number": 101, "head": {"sha": "e" * 40}}},
        )
        self.controller._drain_outbox(self.clock())
        (notice,) = self.notices()
        self.assertEqual(
            notice["body"].splitlines()[0],
            f"**Merge queue (gerat):** the approval of `{head[:7]}` was withdrawn: a new commit was pushed. "
            "Approve the new head once its review is green.",
        )

    def test_the_sweep_catches_changes_no_hook_sees_and_stops_following_final_ones(self):
        from tauceti_queue import controller as module

        self.enable()
        head = self.github.create_pr(101, {"A.lean": "a\n"})
        self.controller.approve(PROJECT, 101, head, "kim-em", 0, dict(self.HUMAN))
        self.controller._drain_outbox(self.clock())
        self.assertEqual(self.controller._state(module.STATUS_OPEN), [1])
        # A path without a hook: the input is cancelled directly.
        self.controller.store.update("inputs", {"id": 1}, state="cancelled", reason="closed")
        self.clock.advance(module.STATUS_SWEEP_SECONDS + 1)
        self.controller.tick()
        (notice,) = self.notices()
        self.assertIn("was withdrawn: the pull request was closed.", notice["body"])
        self.assertEqual(self.controller._state(module.STATUS_OPEN), [])

    def test_a_push_back_to_the_accepted_head_clears_the_warning(self):
        self.enable()
        head = self.github.create_pr(101, {"A.lean": "a\n"})
        self.controller.approve(PROJECT, 101, head, "kim-em", 0, dict(self.HUMAN))
        self.controller.tick()
        for sha in ("f" * 40, head):
            self.controller.handle_event(
                "pull_request",
                {"action": "synchronize", "number": 101, "pull_request": {"number": 101, "head": {"sha": sha}}},
            )
            self.controller._drain_outbox(self.clock())
        (notice,) = self.notices()
        self.assertNotIn("The head is now", notice["body"])
        self.assertIn("use `gerat` instead of `bors`", notice["body"])

    def test_unapprove_reports_the_member_s_batch_and_head(self):
        head, _ = self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        result = self.controller.unapprove(PROJECT, 101, "kim-em")
        self.assertEqual((result["reason"], result["batch_id"], result["head"]), ("member", 1, head))


class Comments(ControllerCase):
    def test_member_comment_text(self):
        batch = {"id": 7, "version": 3}
        clean = {
            "number": 101,
            "accepted_head": "a" * 40,
            "provenance": "clean",
            "commit_sha": "b" * 40,
            "explanation": "",
            "edited_shas": "[]",
        }
        text = self.controller.member_comment(batch, clean)
        self.assertEqual(text.splitlines()[0], "Pull request successfully merged into main.")
        self.assertIn("Build succeeded:", text)
        self.assertIn(f"Merged revision: `{'a' * 40}`.", text)
        self.assertNotIn("edited", text)
        edited = dict(
            clean,
            provenance="edited",
            explanation="Kept #102's version of the lemma.\n\nDropped the duplicate import.",
            edited_shas=json.dumps(["c" * 40, "b" * 40]),
        )
        text = self.controller.member_comment(batch, edited)
        self.assertIn(f"https://github.com/{PROJECT}/commit/{'b' * 40}", text)
        self.assertIn("> Kept #102's version of the lemma.\n>\n> Dropped the duplicate import.", text)
        self.assertIn(f"Related PRs: [#102](https://github.com/{PROJECT}/pull/102).", text)
        self.assertIn(f"Edited revisions: [`{'c' * 12}`](https://github.com/{PROJECT}/commit/{'c' * 40}).", text)
        self.assertIn("refs/tauceti-queue/batches/7/v3", text)
        self.assertEqual(self.controller._mentioned_prs(f"see {PROJECT}#5, other/repo#6 and #7 and #5", exclude=7), [5])
        self.assertEqual(MERGED_TITLE_PREFIX, "[Merged by Bors] - ")


class WithdrawByCommand(ControllerCase):
    """Decision 263 Q3: a person's `r-`/`cancel` takes a PR out of an unsealed batch."""

    HUMAN = {"kind": "issue_comment", "actor_login": "kim-em", "command": "gerat r+"}

    def open_batch_with(self, *numbers):
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()  # 101 is the head
        heads = {}
        for number in numbers:
            heads[number] = self.github.create_pr(number, {f"F{number}.lean": f"{number}\n"})
            self.controller.approve(PROJECT, number, heads[number], "kim-em", 0, dict(self.HUMAN))
        self.controller.tick()
        batch = self.controller.store.row("batches", {"state": "open"})
        self.assertFalse(batch["sealed"])
        self.assertEqual([m["number"] for m in self.controller.members(batch["id"])], list(numbers))
        return batch, heads

    def test_a_member_of_an_unsealed_batch_leaves_it_and_the_batch_is_rebuilt(self):
        self.controller.set_setting("status_notices_enabled", True, "test")
        batch, heads = self.open_batch_with(102, 103)
        waiting_head = self.github.create_pr(104, {"F104.lean": "104\n"})
        self.controller.approve(PROJECT, 104, waiting_head, "kim-em", 0, dict(self.HUMAN))
        waiting = self.controller.input_for(PROJECT, 104)
        self.controller.store.update(
            "inputs", {"id": waiting["id"]}, probe_conflicts=json.dumps({str(batch["id"]): batch["base"]})
        )
        result = self.controller.withdraw_by_command(PROJECT, 102, "kim-em", kind="unapprove")
        self.assertEqual(
            result, {"withdrawn": True, "reason": "unapproved", "head": heads[102], "batch_id": batch["id"]}
        )
        self.assertEqual(json.loads(self.controller.input_for(PROJECT, 104)["probe_conflicts"]), {})
        after = self.controller.store.row("batches", {"id": batch["id"]})
        self.assertEqual(after["version"], batch["version"] + 1)
        (left,) = self.controller.members(after["id"])
        self.assertEqual((left["number"], left["position"]), (103, 0))
        tree = run_git(self.controller.clone, "ls-tree", "--name-only", after["tip"]).split()
        self.assertIn("F103.lean", tree)
        self.assertNotIn("F102.lean", tree)
        row = self.controller.input_for(PROJECT, 102)
        self.assertEqual((row["state"], row["reason"]), ("cancelled", "unapproved"))
        removed = self.controller.store.row("members", {"input_id": row["id"]})
        self.assertEqual((removed["removed"], removed["removed_reason"]), (1, "unapproved"))
        self.controller._drain_outbox(self.clock())
        (notice,) = [c for c in self.github.comments if c["number"] == 102 and c["marker"].startswith("status:")]
        self.assertEqual(
            notice["body"],
            f"**Merge queue (gerat):** the approval of `{heads[102][:7]}` was withdrawn: it was unapproved "
            f"(`gerat r-`), and it left staging batch {batch['id']}.",
        )
        self.assertNotIn("bors-staging", self.github.labels.get(102, set()))
        self.assertIn("bors-staging", self.github.labels.get(103, set()))

    def test_head_and_sealed_members_and_machine_withdrawals_stay(self):
        batch, _ = self.open_batch_with(102)
        refused = self.controller.withdraw_by_command(PROJECT, 101, "kim-em", kind="cancel")
        self.assertEqual((refused["withdrawn"], refused["reason"], refused["why"]), (False, "member", "sealed"))
        self.assertEqual(self.controller.unapprove(PROJECT, 102, "eligibility")["reason"], "member")
        self.assertEqual(len(self.controller.members(batch["id"])), 1, "plain unapprove never removes a member")
        self.controller.store.update("batches", {"id": batch["id"]}, sealed=1)
        refused = self.controller.withdraw_by_command(PROJECT, 102, "kim-em")
        self.assertEqual(refused["why"], "sealed")


class NoRepair(ControllerCase):
    """The `dont-repair-in-queue` opt-out: read at approval, refreshed by label events, sent with tasks."""

    def label_event(self, number, action, name, labels=None):
        pull = {"number": number}
        if labels is not None:
            pull["labels"] = [{"name": label} for label in labels]
        self.controller.handle_event(
            "pull_request", {"action": action, "number": number, "label": {"name": name}, "pull_request": pull}
        )

    def test_label_at_approval_and_label_events_set_the_opt_out(self):
        self.approve(101, {"A.lean": "a\n"}, labels=["Dont-Repair-In-Queue"])
        self.approve(102, {"B.lean": "b\n"})
        rows = {row["number"]: row for row in self.controller.inputs()}
        self.assertEqual((rows[101]["no_repair"], rows[102]["no_repair"]), (1, 0))
        self.label_event(102, "labeled", "dont-repair-in-queue", ["dont-repair-in-queue"])
        self.assertEqual(self.controller.input_for(PROJECT, 102)["no_repair"], 1)
        self.controller.tick()  # both inserted and sealed
        head = self.controller.store.row("batches", {"state": "head"})
        members = {m["number"]: m for m in self.controller.members(head["id"])}
        self.assertEqual((members[101]["no_repair"], members[102]["no_repair"]), (1, 1))
        self.label_event(101, "unlabeled", "dont-repair-in-queue", [])
        self.label_event(101, "labeled", "awaiting-author", ["awaiting-author"])
        members = {m["number"]: m for m in self.controller.members(head["id"])}
        self.assertEqual(members[101]["no_repair"], 0)
        self.assertEqual(self.controller.store.count("journal", {"kind": "no-repair"}), 2)
        self.assertEqual(self.controller.store.count("journal", {"kind": "member-event-ignored"}), 1)
        self.assertEqual(self.controller.status()["counters"]["no_repair_opt_outs"], 2)
        self.assertEqual(
            [m["no_repair"] for m in self.controller.status()["head"]["members"] if m["number"] == 102], [True]
        )

    def test_the_label_list_is_a_setting(self):
        self.assertEqual(DEFAULT_SETTINGS["no_repair_labels"], ["dont-repair-in-queue"])
        with self.assertRaises(ControllerError):
            self.controller.set_setting("no_repair_labels", "dont-repair-in-queue", "operator")
        with self.assertRaises(ControllerError):
            self.controller.set_setting("no_repair_labels", [1], "operator")
        self.controller.set_setting("no_repair_labels", ["dont-repair-in-queue", "no-agents"], "operator")
        self.approve(101, {"A.lean": "a\n"}, labels=["no-agents"])
        self.assertEqual(self.controller.input_for(PROJECT, 101)["no_repair"], 1)

    def test_tasks_carry_the_opt_out_and_an_unattributed_withdrawal_says_so(self):
        self.github.ci_policy = lambda *_: ("fail", [{"kind": "compiler", "module": "B.lean", "message": "boom"}])
        self.approve(101, {"A.lean": "a\n"})
        self.approve(102, {"B.lean": "b\n"}, labels=["dont-repair-in-queue"])
        self.controller.tick()
        self.github.complete_runs()
        self.controller.handle_event("status", {"sha": self.github.runs[0].head_sha, "context": "build"})
        self.controller.tick()
        agent = ScriptedAgent(
            "agent",
            "admin-worker",
            self.repo,
            self.root / "agent",
            lambda task: {f"{PROJECT}#102": Resolution(empty=True, explanation="Emptied; it would not build.")},
        )
        self.assertTrue(agent.run(self.controller).accepted)
        reductions = self.controller.store.rows("journal", {"kind": "member-reduced-to-empty"})
        self.assertEqual(len(reductions), 1)
        reduced = loads(reductions[0]["detail"])
        self.assertTrue(self.controller._commit_empty(reduced["commit"]))
        self.assertEqual({m.number: m.no_repair for m in agent.tasks[0].members}, {101: False, 102: True})
        record = loads(self.controller.input_for(PROJECT, 102)["anticipated"])
        self.assertEqual((record["stage"], record["interacting"]), ("unattributed", None))
        self.controller.tick()
        body = self.github.comments_for(102)[0]["body"]
        self.assertIn("could not attribute the change to another PR, file or finding", body)
        self.assertIn("> Emptied; it would not build.", body)
        self.assertEqual(self.controller.status()["anticipated"], [], "nothing to follow")


class BlockingLabelAfterApproval(ControllerCase):
    """A blocking label (`hold`, `wip`, ...) added to an approved PR keeps it out of batches until it goes."""

    def label_event(self, number, action, name, labels, **pull):
        self.github.labels[number] = set(labels)
        self.controller.handle_event(
            "pull_request",
            {
                "action": action,
                "number": number,
                "label": {"name": name},
                "pull_request": {"number": number, "labels": [{"name": label} for label in labels], **pull},
            },
        )

    def held(self, number):
        row = self.controller.input_for(PROJECT, number)
        return row["state"], json.loads(row["blocked_labels"])

    def test_a_waiting_input_is_held_while_labelled_and_placed_once_it_goes(self):
        head, result = self.approve(101, {"A.lean": "a\n"})
        self.label_event(101, "labeled", "Hold", ["Hold"])
        self.assertEqual(self.held(101), ("waiting", ["hold"]))
        self.controller.tick()
        self.assertEqual(self.controller.store.count("members"), 0, "a held input joins no batch")
        self.assertEqual(self.controller.status()["waiting"]["inputs"][0]["blocked_labels"], ["hold"])
        self.label_event(101, "labeled", "wip", ["Hold", "wip"])
        self.label_event(101, "unlabeled", "Hold", ["wip"])
        self.controller.tick()
        self.assertEqual(self.held(101), ("waiting", ["wip"]), "wip still blocks")
        self.label_event(101, "unlabeled", "wip", [])
        row = self.controller.input_for(PROJECT, 101)
        self.assertEqual((row["id"], row["approved_at"]), (result["input"]["id"], result["input"]["approved_at"]))
        self.controller.tick()
        self.assertEqual(self.held(101), ("inserted", []))

    def test_a_delivery_without_a_label_list_applies_its_one_label(self):
        self.approve(101, {"A.lean": "a\n"})
        for action in ("labeled", "unlabeled"):
            self.controller.handle_event(
                "pull_request", {"action": action, "number": 101, "label": {"name": "wip"}, "pull_request": {}}
            )
            self.assertEqual(self.held(101), ("waiting", ["wip"] if action == "labeled" else []))

    def test_a_label_arriving_during_the_probe_keeps_the_input_out(self):
        self.approve(101, {"A.lean": "a\n"})
        build = chain.build

        def label_then_build(*args, **kwargs):
            status = self.controller.status()
            self.assertEqual(status["waiting"]["count"], 0)
            self.assertIn(101, status["pending_input_numbers"])
            self.label_event(101, "labeled", "hold", ["hold"])
            return build(*args, **kwargs)

        with mock.patch.object(chain, "build", label_then_build):
            self.controller.tick()
        self.assertEqual(self.held(101), ("waiting", ["hold"]))
        self.assertEqual(self.controller.store.count("members"), 0)

    def test_a_member_is_not_withdrawn_by_a_blocking_label(self):
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        self.label_event(101, "labeled", "hold", ["hold"])
        self.assertEqual(self.held(101), ("inserted", ["hold"]), "kept in its batch, recorded should it return")

    def test_a_delivery_for_another_head_is_ignored(self):
        self.approve(101, {"A.lean": "a\n"})
        self.label_event(101, "labeled", "hold", ["hold"], head={"sha": "f" * 40})
        self.assertEqual(self.held(101), ("waiting", []))


class SprintMode(ControllerCase):
    """`sprint_label`: switching it on dissolves the open batches, keeping the head and every approval,
    and only inputs whose PR carries the label enter batches until it is cleared."""

    def label_event(self, number, action, name, labels):
        self.controller.handle_event(
            "pull_request",
            {
                "action": action,
                "number": number,
                "label": {"name": name},
                "pull_request": {"number": number, "labels": [{"name": label} for label in labels]},
            },
        )

    def batch_numbers(self, state):
        return {
            batch["id"]: sorted(m["number"] for m in self.controller.members(batch["id"]) if not m["withdrawn"])
            for batch in self.controller.store.rows("batches", {"state": state})
        }

    def test_switching_on_dissolves_open_batches_and_admits_only_labelled_inputs(self):
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        self.approve(102, {"B.lean": "b\n"}, labels=["GRH"])
        self.approve(103, {"C.lean": "c\n"})
        self.controller.tick()
        self.assertEqual(list(self.batch_numbers("open").values()), [[102, 103]])
        before = {n: self.controller.input_for(PROJECT, n) for n in (102, 103)}

        self.controller.set_setting("sprint_label", "grh", "operator")
        self.assertEqual(self.batch_numbers("head"), {head["id"]: [101]}, "the head is untouched")
        self.assertEqual(self.batch_numbers("open"), {})
        for number, row in before.items():
            after = self.controller.input_for(PROJECT, number)
            self.assertEqual(
                (after["id"], after["state"], after["approved_at"], after["head_sha"]),
                (row["id"], "waiting", row["approved_at"], row["head_sha"]),
                "back to waiting with its approval and age kept",
            )
        self.assertEqual(self.controller.store.count("journal", {"kind": "sprint-evicted"}), 1)

        self.controller.tick()
        self.assertEqual(list(self.batch_numbers("open").values()), [[102]], "only the labelled input")
        self.assertEqual(self.controller.input_for(PROJECT, 103)["state"], "waiting")

        self.label_event(103, "labeled", "grh", ["grh"])
        self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, 103)["state"], "inserted")

        self.controller.set_setting("sprint_label", "", "operator")
        self.approve(104, {"D.lean": "d\n"})
        self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, 104)["state"], "inserted", "normal batching again")
        self.assertEqual(self.batch_numbers("head"), {head["id"]: [101]})

    def test_discovery_records_labels_on_a_waiting_input(self):
        self.approve(101, {"A.lean": "a\n"})
        self.controller.set_setting("sprint_label", "grh", "operator")
        self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, 101)["state"], "waiting")
        self.controller.observe_labels(101, ["GRH", "t-algebra"])
        self.assertEqual(json.loads(self.controller.input_for(PROJECT, 101)["labels"]), ["grh", "t-algebra"])
        self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, 101)["state"], "inserted")

    def test_the_label_going_during_the_probe_keeps_the_input_out(self):
        self.approve(101, {"A.lean": "a\n"}, labels=["grh"])
        self.controller.set_setting("sprint_label", "grh", "operator")
        build = chain.build

        def unlabel_then_build(*args, **kwargs):
            self.label_event(101, "unlabeled", "grh", [])
            return build(*args, **kwargs)

        with mock.patch.object(chain, "build", unlabel_then_build):
            self.controller.tick()
        row = self.controller.input_for(PROJECT, 101)
        self.assertEqual((row["state"], row["last_probe"]), ("waiting", "sprint-label"))
        self.assertEqual(self.controller.store.count("members"), 0)

    def test_an_emergency_request_without_the_label_still_gets_its_batch(self):
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller.store.row("batches", {"state": "head"})
        self.controller.set_setting("sprint_label", "grh", "operator")
        self.controller.set_setting("emergency_enabled", True, "operator")
        self.approve(102, {"B.lean": "b\n"})
        accepted = self.controller.request_emergency(PROJECT, 102, "admin-worker", surface="test")
        self.assertTrue(accepted["accepted"], accepted)
        for _ in range(3):
            self.controller.tick()
        row = self.controller.input_for(PROJECT, 102)
        self.assertEqual(row["state"], "inserted", self.controller._reasons)
        emergency = self.controller.store.row("batches", {"id": row["batch_id"]})
        self.assertEqual(emergency["urgent"], 2)
        self.assertEqual(self.controller.store.count("journal", {"kind": "emergency-ended"}), 0, "no churn")
        self.assertEqual(self.controller.store.row("batches", {"id": head["id"]})["state"], "head")

    def test_a_head_the_emergency_batch_evicted_is_kept(self):
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        self.approve(102, {"B.lean": "b\n"})
        self.controller.tick()
        [evicted] = self.batch_numbers("open")
        eviction = self.controller._eviction
        with mock.patch.object(
            self.controller, "_eviction", side_effect=lambda b: {"version": 1} if b["id"] == evicted else eviction(b)
        ):
            self.controller.set_setting("sprint_label", "grh", "operator")
        self.assertEqual(self.batch_numbers("open"), {evicted: [102]})

    def test_a_failed_dissolution_leaves_the_sprint_off(self):
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        self.approve(102, {"B.lean": "b\n"})
        self.controller.tick()
        with mock.patch.object(self.controller, "_dissolve_batch", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.controller.set_setting("sprint_label", "grh", "operator")
        self.assertEqual(self.controller.setting("sprint_label"), "")
        self.assertEqual(len(self.batch_numbers("open")), 1, "the open batch is kept")

    def test_the_label_is_a_plain_name(self):
        with self.assertRaises(ControllerError):
            self.controller.set_setting("sprint_label", " grh", "operator")


def controller_error(code, detail):
    from tauceti_queue.controller import ControllerError

    return ControllerError(code, detail)


class StalledEmergencyHead(ControllerCase):
    """An emergency head whose repair only gives its task back is ejected as `gerat emergency-` and
    `gerat r-` would eject it (docs/queue/escalation.md, "Ejecting a stalled emergency head"). Batch
    1585 (TauCeti#54880) held the head for 26 hours on 8 and 9 Dec 2026 while its repair task 2165 was
    released about 48 times as `agent_failed` without a submission."""

    def setUp(self):
        super().setUp()
        self.github.ci_policy = lambda *_: ("fail", [{"kind": "compiler", "module": "M.lean", "message": "boom"}])
        self.controller.set_setting("emergency_enabled", True, "t")
        self.approve(101, {"A.lean": "a\n"})
        self.assertTrue(self.controller.request_emergency(PROJECT, 101, "admin-worker", surface="test")["accepted"])
        self.controller.tick()
        self.github.complete_runs()
        self.controller.handle_event("status", {"sha": self.github.runs[0].head_sha, "context": "build"})
        self.controller.tick()
        self.emergency = self.controller._head()
        self.assertEqual(self.emergency["urgent"], 2)
        self.assertEqual(self.controller._open_task(self.emergency)["kind"], "repair")

    def release(self, reason="agent_failed", error="not acceptable"):
        task = self.controller.claim_task("repair-1", "admin-worker", worker_revision="a" * 40)
        self.assertIsNotNone(task, "the task is still offered")
        self.controller.release_task(task.task_id, task.claim_token, reason, error)
        self.clock.advance(1200)  # task 2165's claims each ran an agent session of about 20 minutes
        return task

    def ejections(self):
        return self.controller.store.journal_entries("stalled-head-eject")

    def test_releases_without_a_submission_eject_the_head_as_emergency_minus_and_r_minus(self):
        for _ in range(5):
            task = self.release()
        self.controller.tick()
        self.assertEqual(self.ejections(), [])
        self.release()
        self.assertIsNone(self.controller.claim_task("repair-1", "admin-worker"), "held for the ejection")
        self.approve(102, {"B.lean": "b\n"})
        self.controller.tick()
        [entry] = self.ejections()
        self.assertEqual((entry["batch_id"], entry["detail"]["releases"]), (self.emergency["id"], 6))
        self.assertEqual(self.controller.store.row("batches", {"id": self.emergency["id"]})["state"], "removed")
        [ended] = self.controller.store.journal_entries("emergency-ended")
        self.assertEqual(ended["detail"]["cause"], "stalled")
        row = self.controller.input_for(PROJECT, 101)
        self.assertEqual((row["state"], row["reason"]), ("cancelled", "unapproved"))
        self.assertEqual(self.controller.store.row("tasks", {"id": task.task_id})["state"], "superseded")
        [escalated] = [
            e
            for e in self.controller.store.journal_entries("escalated")
            if e["detail"]["action"] == "stalled-head-ejected"
        ]
        kept = escalated["detail"]["kept"]
        self.assertIn(f"refs/tauceti-queue/batches/{self.emergency['id']}/v{self.emergency['version']}", kept[0])
        self.assertIsNotNone(
            self.controller.store.row(
                "outbox", {"key": f"notify:stalled-head-ejected:{self.emergency['id']}:{task.task_id}"}
            )
        )
        comment = self.controller.store.row(
            "outbox", {"kind": "comment", "key": f"stalled-head-ejected:{row['id']}:{self.emergency['id']}"}
        )
        self.assertIn(kept[0], json.loads(comment["payload"])["body"])
        self.assertTrue(any("stalled-head-ejected" in a for a in self.controller.status()["alerts"]))
        self.assertIsNone(self.controller._state("stalled_head_eject"))
        self.controller.tick()
        self.assertEqual(len(self.ejections()), 1, "once")
        self.assertEqual(self.controller.input_for(PROJECT, 102)["state"], "inserted", "the queue moves on")

    def test_a_crash_loop_ends_the_emergency_batch_but_keeps_the_approval(self):
        # Batch 506's repair task 1521 was given back 332 times as `KeyError: 'members'`: a worker bug.
        for _ in range(6):
            self.release(error="KeyError: 'members'")
        self.controller.tick()
        self.assertEqual(self.controller.store.row("batches", {"id": self.emergency["id"]})["state"], "removed")
        [ended] = self.controller.store.journal_entries("emergency-ended")
        self.assertEqual(ended["detail"]["cause"], "stalled")
        self.assertNotEqual(self.controller.input_for(PROJECT, 101)["state"], "cancelled", "no approval withdrawn")
        [escalated] = [
            e
            for e in self.controller.store.journal_entries("escalated")
            if e["detail"]["action"] == "stalled-head-ejected"
        ]
        self.assertIn("its approval stands", escalated["detail"]["detail"])
        self.assertIn("KeyError", " ".join(escalated["detail"]["lines"]))
        self.assertEqual(escalated["detail"]["withdrawal"], "crash-loop")

    def test_a_signal_killed_agent_keeps_the_approval(self):
        # A shell reports SIGABRT as 134 and SIGSEGV as 139: a worker crash, not the agent's judgement.
        for _ in range(5):
            self.release()
        self.release(error="agent exited 139\nlocal validation ...")
        self.controller.tick()
        self.assertEqual(self.controller.store.row("batches", {"id": self.emergency["id"]})["state"], "removed")
        [entry] = self.ejections()
        self.assertFalse(entry["detail"]["withdraw"])
        self.assertNotEqual(self.controller.input_for(PROJECT, 101)["state"], "cancelled", "no approval withdrawn")

    def test_one_infrastructure_release_keeps_the_approval(self):
        for _ in range(5):
            self.release()
        self.release(reason="artifacts_unavailable", error="the build cache is unreachable")
        self.controller.tick()
        self.assertEqual(self.controller.store.row("batches", {"id": self.emergency["id"]})["state"], "removed")
        self.assertNotEqual(self.controller.input_for(PROJECT, 101)["state"], "cancelled")

    def reject(self):
        task = self.controller.claim_task("repair-1", "admin-worker", worker_revision="a" * 40)
        self.assertIsNotNone(task, "the task is still offered")
        # A chain that drops the member (its tip is the base) is rejected as `invalid-chain`.
        result = self.controller.submit_task(task.task_id, task.claim_token, self.emergency["base"], "")
        self.assertEqual(result.reason, "invalid-chain")
        self.clock.advance(1200)
        return result

    def test_rejected_results_in_a_row_eject_the_head(self):
        for _ in range(5):
            self.reject()
        self.controller.tick()
        self.assertEqual(self.ejections(), [], "five rejected results")
        reason = self.reject().reason
        self.controller.tick()
        [entry] = self.ejections()
        self.assertEqual(entry["detail"]["releases"], 6)
        self.assertIn("rejected", entry["detail"]["rule"])
        self.assertIn(f"rejected {reason}", entry["detail"]["reasons"])
        row = self.controller.input_for(PROJECT, 101)
        self.assertEqual((row["state"], row["reason"]), ("cancelled", "unapproved"), "the agent's own results")

    def test_a_submission_starts_the_count_again(self):
        for _ in range(5):
            self.release()
        task = self.controller.claim_task("repair-1", "admin-worker", worker_revision="a" * 40)
        notes = {"repair_checkpoint": [{"kind": "lint", "module": "M.lean", "message": "x"}]}
        self.controller.submit_task(task.task_id, task.claim_token, task.tip, json.dumps(notes), checkpoint=True)
        self.clock.advance(1200)
        for _ in range(5):
            self.release()
        self.controller.tick()
        self.assertEqual(self.ejections(), [], "a repair that still submits is not ejected")
        self.release()
        self.controller.tick()
        self.assertEqual(len(self.ejections()), 1)

    def test_stops_inference_outages_and_superseded_claims_do_not_count(self):
        for _ in range(4):
            self.release(reason="worker-stopped", error="stopped")
            self.release(reason="inference_unavailable", error="429")
        for _ in range(4):
            task = self.controller.claim_task("repair-1", "admin-worker", worker_revision="a" * 40)
            self.controller.store.update(
                "claims", {"token": task.claim_token}, released_at=self.clock(), release_reason="superseded"
            )
            self.clock.advance(1200)
        self.clock.advance(4 * 3600)
        self.controller.tick()
        self.assertEqual(self.ejections(), [])

    def test_hours_without_a_submission_eject_a_head_claimed_repeatedly(self):
        self.controller.set_setting("stalled_head_eject_releases", 0, "t")
        self.release()
        self.release()
        self.clock.advance(3 * 3600)
        self.controller.tick()
        self.assertEqual(self.ejections(), [], "given back only twice")
        self.release()
        self.controller.tick()
        [entry] = self.ejections()
        self.assertIn("no accepted result for", entry["detail"]["rule"])

    def test_a_live_claim_is_waited_for(self):
        self.controller.set_setting("stalled_head_eject_releases", 0, "t")
        self.controller.set_setting("claim_ttl_seconds", 6 * 3600, "t")  # a long repair, renewed
        for _ in range(3):
            self.release()
        task = self.controller.claim_task("repair-1", "admin-worker", worker_revision="a" * 40)
        self.clock.advance(3 * 3600)
        reasons = self.controller.tick()
        self.assertEqual(self.ejections(), [])
        self.assertTrue(any("ejected once its claims end" in r for r in reasons), reasons)
        self.controller.release_task(task.task_id, task.claim_token, "agent_failed", "not acceptable")
        self.assertIsNone(self.controller.claim_task("repair-1", "admin-worker"), "not offered again")
        self.controller.tick()
        self.assertEqual(len(self.ejections()), 1)

    def test_an_ejection_cut_short_is_finished_by_the_next_pass(self):
        for _ in range(6):
            self.release()
        with mock.patch.object(self.controller, "_withdraw", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.controller.tick()
        self.assertIsNotNone(self.controller._state("stalled_head_eject"))
        self.assertEqual(self.controller.store.row("batches", {"id": self.emergency["id"]})["state"], "removed")
        self.assertEqual(self.controller.input_for(PROJECT, 101)["state"], "waiting")
        self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, 101)["state"], "cancelled")
        self.assertIsNone(self.controller._state("stalled_head_eject"))
        self.assertEqual(len(self.controller.store.journal_entries("emergency-ended")), 1)

    def test_a_refused_promotion_does_not_hold_the_ejection(self):
        # A pass whose promotion `main` refused (`parent-changed`, then a rebase conflict at the same
        # version) is never promoted again, so it does not keep a stalled head in place.
        for _ in range(6):
            self.release()
        head = self.controller._head()
        attempt = self.controller._current_attempt(head)
        self.controller.store.update("ci_attempts", {"id": attempt["id"]}, outcome="pass")
        self.assertTrue(self.controller._stalled_head_landing(head))
        with self.controller.store.transaction():
            self.controller._enqueue("promote", f"promote:{head['id']}:{head['version']}:{head['tip']}", {})
        self.assertTrue(self.controller._stalled_head_landing(head), "a pending promotion")
        self.controller.store.update("outbox", {"kind": "promote"}, state="done")
        self.assertFalse(self.controller._stalled_head_landing(head))
        self.controller._canonical = "f" * 40
        self.assertFalse(self.controller._stalled_head_landing(head), "verified on a base `main` has left")

    def test_evidence_against_an_earlier_main_waits_for_the_rebase(self):
        for _ in range(6):
            self.release()
        head = self.controller._head()
        self.assertIsNotNone(self.controller._stalled_head(head, self.clock()))
        self.controller._canonical = "f" * 40
        self.assertIsNone(self.controller._stalled_head(head, self.clock()))

    def test_speculative_claims_before_the_staging_verdict_do_not_count(self):
        for _ in range(6):
            task = self.release()
        row = self.controller.store.row("tasks", {"id": task.task_id})
        turned = [*json.loads(row["diagnostics"]), {"kind": "parallel_check", "was_proactive": True}]
        self.controller.store.update("tasks", {"id": task.task_id}, diagnostics=json.dumps(turned))
        attempt = self.controller._current_attempt(self.controller._head())
        self.controller.store.update("ci_attempts", {"id": attempt["id"]}, run_completed_at=self.clock())
        self.controller.tick()
        self.assertEqual(self.ejections(), [], "every release came before the verdict")
        self.clock.advance(1)
        for _ in range(6):
            self.release()
        self.controller.tick()
        self.assertEqual(len(self.ejections()), 1)

    def test_an_ejection_overtaken_by_a_rebuild_is_abandoned(self):
        for _ in range(6):
            self.release()
        with mock.patch.object(self.controller, "_end_emergency", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.controller.tick()
        self.controller.store.update("batches", {"id": self.emergency["id"]}, version=self.emergency["version"] + 1)
        with mock.patch.object(self.controller, "_reconcile_head"):
            self.controller.tick()
        self.assertIsNone(self.controller._state("stalled_head_eject"))
        [abandoned] = self.controller.store.journal_entries("stalled-head-eject-abandoned")
        self.assertEqual(abandoned["detail"]["reason"], "rebuilt")
        self.assertEqual(self.controller.store.row("batches", {"id": self.emergency["id"]})["state"], "head")
        self.assertNotEqual(self.controller.input_for(PROJECT, 101)["state"], "cancelled")

    def test_a_withdrawal_the_controller_refuses_is_reported_not_retried(self):
        for _ in range(6):
            self.release()
        error = controller_error("forgejo-inert", "native queue admission is not enabled")
        with mock.patch.object(self.controller, "_withdraw", side_effect=error):
            self.controller.tick()
        self.assertIsNone(self.controller._state("stalled_head_eject"))
        [escalated] = [
            e
            for e in self.controller.store.journal_entries("escalated")
            if e["detail"]["action"] == "stalled-head-ejected"
        ]
        self.assertIn("could not be withdrawn (forgejo-inert)", escalated["detail"]["detail"])

    def test_a_pass_on_the_current_main_holds_the_ejection(self):
        for _ in range(6):
            self.release()
        attempt = self.controller._current_attempt(self.controller._head())
        self.controller.store.update("ci_attempts", {"id": attempt["id"]}, outcome="pass")
        with mock.patch.object(self.controller, "_reconcile_head"):
            self.controller.tick()
        self.assertEqual(self.ejections(), [])

    def test_a_claim_past_its_lease_is_released_before_the_ejection(self):
        self.controller.set_setting("stalled_head_eject_releases", 0, "t")
        for _ in range(3):
            self.release()
        self.controller.claim_task("repair-1", "admin-worker", worker_revision="a" * 40)
        self.clock.advance(3 * 3600)
        # The lease lapsed after this pass's own expiry sweep: the pass waits rather than act without it.
        with mock.patch.object(self.controller, "_expire_claims"):
            self.controller.tick()
        self.assertEqual(self.ejections(), [])
        self.controller.tick()
        [entry] = self.ejections()
        self.assertFalse(entry["detail"]["withdraw"], "an expired lease is not the agent's judgement")

    def test_a_crash_after_a_rejected_result_keeps_the_approval(self):
        for _ in range(5):
            self.release()
        task = self.controller.claim_task("repair-1", "admin-worker", worker_revision="a" * 40)
        self.assertEqual(
            self.controller.submit_task(task.task_id, task.claim_token, self.emergency["base"], "").reason,
            "invalid-chain",
        )
        self.controller.release_task(task.task_id, task.claim_token, "agent_failed", "KeyError: 'members'")
        self.controller.tick()
        [entry] = self.ejections()
        self.assertFalse(entry["detail"]["withdraw"])
        self.assertNotEqual(self.controller.input_for(PROJECT, 101)["state"], "cancelled")

    def test_a_verification_timeout_or_lost_worktree_keeps_the_approval(self):
        from tauceti_queue import controller as controller_module

        for error in (
            "lake build --iofail exited 124:\n...",
            "The worker's verification build timed out (exit 124).\nThe worker's verification of the chain failed:",
            "delivery retry: the worktree is gone",
            "SandboxUnavailable: bwrap could not start",
            "agent exited 70\nlocal validation ...",
            "The worker's verification build did not finish normally (exit -9).\n...",
            "lake build --iofail exited 127:\n...",
            "EndpointMissing: /tasks/7/submit",
        ):
            with self.subTest(error=error):
                self.assertTrue(controller_module.STALLED_HEAD_CRASH.search(error))
        # A shell reports a process a signal killed as 128 + the signal number.
        for code in (129, 130, 134, 137, 139, 143, 159, 192):
            error = f"lake build --iofail exited {code}:\n..."
            with self.subTest(error=error):
                self.assertTrue(controller_module.STALLED_HEAD_CRASH.search(error))
        for error in (
            "agent exited 134\nlocal validation ...",
            "The worker's verification build exited with code 139.",
        ):
            with self.subTest(error=error):
                self.assertTrue(controller_module.STALLED_HEAD_CRASH.search(error))
        for judgement in (
            "the repair would remove a theorem",
            "The worker's verification of the chain failed:\nTauCeti/A.lean:1:0: error: x",
            "TauCetiProject/TauCeti#101: the conflict stays unresolved",
            "agent exited 1\nlocal validation ...",
            "agent exited 2\nlocal validation ...",
            "agent exited 128\nlocal validation ...",
            "agent exited 193\nlocal validation ...",
        ):
            with self.subTest(judgement=judgement):
                self.assertFalse(controller_module.STALLED_HEAD_CRASH.search(judgement))

    def test_a_resumed_ejection_does_not_withdraw_a_newer_approval(self):
        for _ in range(6):
            self.release()
        with mock.patch.object(self.controller, "_record_escalation", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, 101)["state"], "cancelled")
        self.approve(101, {"A.lean": "a2\n"})
        fresh = self.controller.input_for(PROJECT, 101)
        self.assertEqual(fresh["state"], "waiting")
        self.controller.tick()
        self.assertIsNone(self.controller._state("stalled_head_eject"))
        self.assertNotEqual(self.controller.store.row("inputs", {"id": fresh["id"]})["state"], "cancelled")

    def test_a_resumed_ejection_runs_before_insertion(self):
        for _ in range(6):
            self.release()
        with mock.patch.object(self.controller, "_withdraw", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.controller.tick()
        order = []
        resume = self.controller._resume_stalled_head_eject
        insertion = self.controller._insertion_passes
        with (
            mock.patch.object(
                self.controller,
                "_resume_stalled_head_eject",
                side_effect=lambda now: order.append("resume") or resume(now),
            ),
            mock.patch.object(
                self.controller, "_insertion_passes", side_effect=lambda now: order.append("insert") or insertion(now)
            ),
        ):
            self.controller.tick()
        self.assertEqual(order[:2], ["resume", "insert"])
        row = self.controller.input_for(PROJECT, 101)
        self.assertEqual((row["state"], row["reason"]), ("cancelled", "unapproved"))

    def test_a_resumed_ejection_keeps_the_approval_after_a_crash_found_since(self):
        # Recorded as the agent's judgement, then cut short before the batch ended; a crash release of a
        # claim still open then (a late worker report) is evidence the resumed pass acts on.
        for _ in range(5):
            self.release()
        late = self.controller.claim_task("repair-1", "admin-worker", worker_revision="a" * 40)
        self.controller.release_task(late.task_id, late.claim_token, "agent_failed", "not acceptable")
        with mock.patch.object(self.controller, "_end_emergency", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.controller.tick()
        self.assertTrue(self.controller._state("stalled_head_eject")["withdraw"])
        self.assertNotEqual(self.controller.store.row("batches", {"id": self.emergency["id"]})["state"], "removed")
        claim = self.controller.store.rows("claims", {"task_id": late.task_id}, order="id DESC")[0]
        self.controller.store.update("claims", {"id": claim["id"]}, release_reason="artifacts_unavailable")
        self.controller.tick()
        self.assertEqual(self.controller.store.row("batches", {"id": self.emergency["id"]})["state"], "removed")
        self.assertNotEqual(self.controller.input_for(PROJECT, 101)["state"], "cancelled", "approval kept")
        self.assertIsNone(self.controller._state("stalled_head_eject"))

    def test_a_push_to_main_not_yet_read_defers_the_ejection(self):
        for _ in range(6):
            self.release()
        with mock.patch.object(self.controller, "_observe_canonical"):
            self.controller.handle_event("push", {"ref": "refs/heads/main"})
            self.controller.tick()
        self.assertEqual(self.ejections(), [])
        self.assertNotEqual(self.controller.store.row("batches", {"id": self.emergency["id"]})["state"], "removed")
        self.controller.tick()
        self.assertEqual(len(self.ejections()), 1, "ejected once main is read again")

    def test_a_promotion_left_pending_for_an_earlier_revision_does_not_hold_the_ejection(self):
        for _ in range(6):
            self.release()
        self.controller.store.insert(
            "outbox",
            kind="promote",
            key=f"promote:{self.emergency['id']}:{self.emergency['version'] - 1}:{'0' * 40}",
            payload="{}",
            state="pending",
            next_attempt_at=self.clock() + 10**6,
            created_at=self.clock(),
        )
        self.controller.tick()
        self.assertEqual(len(self.ejections()), 1)

    def test_a_cut_short_withdrawal_still_removes_the_membership_label(self):
        self.controller.set_setting("membership_label", "bors-staging", "t")
        for _ in range(6):
            self.release()
        with mock.patch.object(self.controller, "_remove_membership_label", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.controller.tick()
        row = self.controller.input_for(PROJECT, 101)
        self.assertEqual((row["state"], row["reason"]), ("cancelled", "unapproved"))
        self.controller.tick()
        self.assertIsNotNone(self.controller.store.row("outbox", {"key": f"withdrawn-labels:{row['id']}"}))
        self.assertIsNone(self.controller._state("stalled_head_eject"))

    def test_a_speculative_repair_alongside_staging_is_not_ejected(self):
        for _ in range(6):
            task = self.release()
        row = self.controller.store.row("tasks", {"id": task.task_id})
        speculative = [*json.loads(row["diagnostics"]), {"kind": "parallel_check", "proactive": True}]
        self.controller.store.update("tasks", {"id": task.task_id}, diagnostics=json.dumps(speculative))
        self.controller.tick()
        self.assertEqual(self.ejections(), [], "staging still decides")

    def test_a_resumed_ejection_rechecks_the_stall_before_ending_the_batch(self):
        for _ in range(6):
            self.release()
        with mock.patch.object(self.controller, "_end_emergency", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.controller.tick()
        # Before the next pass, `main` moved: the recorded evidence is against an earlier `main`.
        self.controller._canonical = "f" * 40
        with self.controller.store.transaction():
            self.controller._finish_stalled_head_eject(self.controller._state("stalled_head_eject"), self.clock())
        [abandoned] = self.controller.store.journal_entries("stalled-head-eject-abandoned")
        self.assertEqual(abandoned["detail"]["reason"], "no-longer-stalled")
        self.assertEqual(self.controller.store.row("batches", {"id": self.emergency["id"]})["state"], "head")
        self.assertNotEqual(self.controller.input_for(PROJECT, 101)["state"], "cancelled")

    def test_claims_before_the_conversion_of_a_speculative_task_do_not_count(self):
        for _ in range(6):
            task = self.release()
        row = self.controller.store.row("tasks", {"id": task.task_id})
        turned = [
            *json.loads(row["diagnostics"]),
            {"kind": "parallel_check", "was_proactive": True, "converted_at": self.clock()},
        ]
        self.controller.store.update("tasks", {"id": task.task_id}, diagnostics=json.dumps(turned))
        self.controller.tick()
        self.assertEqual(self.ejections(), [])

    def test_the_withdrawn_pr_loses_its_membership_label(self):
        self.controller.set_setting("publication_enabled", True, "t")
        for _ in range(6):
            self.release()
        self.controller.tick()
        row = self.controller.input_for(PROJECT, 101)
        self.assertEqual(row["state"], "cancelled")
        entry = self.controller.store.row("outbox", {"key": f"withdrawn-labels:{row['id']}"})
        self.assertIsNotNone(entry)
        self.assertEqual(json.loads(entry["payload"])["remove"], ["bors-staging"])

    def test_a_crash_loop_record_from_before_attribution_is_finished(self):
        for _ in range(6):
            self.release(error="KeyError: 'members'")
        with mock.patch.object(self.controller, "_record_escalation", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.controller.tick()
        record = self.controller._state("stalled_head_eject")
        # #1245's record: the counts, no `mode` or `attribution`.
        old = {k: v for k, v in record.items() if k not in ("mode", "attribution")} | {"crashes": 6}
        with self.controller.store.transaction():
            self.controller._set_state("stalled_head_eject", old)
        self.controller.tick()
        self.assertIsNone(self.controller._state("stalled_head_eject"))
        [escalated] = [
            e
            for e in self.controller.store.journal_entries("escalated")
            if e["detail"]["action"] == "stalled-head-ejected"
        ]
        self.assertIn("6 of the 6 events of the stall were worker crashes", escalated["detail"]["detail"])

    def test_turned_off_nothing_is_ejected(self):
        self.controller.set_setting("stalled_head_eject_releases", 0, "t")
        self.controller.set_setting("stalled_head_eject_seconds", 0, "t")
        for _ in range(8):
            self.release()
        self.clock.advance(6 * 3600)
        self.controller.tick()
        self.assertEqual(self.ejections(), [])


class StalledOrdinaryHead(ControllerCase):
    """The stalled-head rule on an ordinary head (docs/queue/escalation.md, "Pulling a stalled ordinary
    head"): the member the stalled task names is pulled as `gerat eject` would pull it; a stall no one
    member explains ends the batch with every member waiting again, once per member. The rule is off
    by default, so these tests turn it on."""

    def setUp(self):
        super().setUp()
        self.controller.set_setting("stalled_head_eject_ordinary", True, "t")

    def head_of_two(self, module="TauCeti.A"):
        self.github.ci_policy = lambda *_: ("fail", [{"kind": "compiler", "module": module, "message": "boom"}])
        self.approve(101, {"TauCeti/A.lean": "a\n"})
        self.approve(102, {"TauCeti/B.lean": "b\n"})
        return self.fail_head()

    def fail_head(self):
        self.controller.tick()
        self.github.complete_runs()
        for run in self.github.runs:
            self.controller.handle_event("status", {"sha": run.head_sha, "context": "build"})
        self.controller.tick()
        head = self.controller._head()
        self.assertEqual(self.controller._open_task(head)["kind"], "repair")
        return head

    def release(self, times=1, reason="agent_failed", error="not acceptable"):
        for _ in range(times):
            task = self.controller.claim_task("repair-1", "admin-worker", worker_revision="a" * 40)
            self.assertIsNotNone(task, "the task is still offered")
            self.controller.release_task(task.task_id, task.claim_token, reason, error)
            self.clock.advance(1200)
        return task

    def escalations(self, action):
        return [e for e in self.controller.store.journal_entries("escalated") if e["detail"]["action"] == action]

    def test_a_stall_one_member_explains_pulls_that_member_and_requeues_the_rest(self):
        head = self.head_of_two()
        self.assertEqual(len(self.controller._members(head["id"])), 2)
        task = self.release(5)
        self.controller.tick()
        self.assertEqual(self.controller.store.row("batches", {"id": head["id"]})["state"], "head")
        self.release()
        self.assertIsNone(self.controller.claim_task("repair-1", "admin-worker"), "held for the ejection")
        self.controller.tick()
        self.assertEqual(self.controller.store.row("batches", {"id": head["id"]})["state"], "removed")
        pulled = self.controller.input_for(PROJECT, 101)
        self.assertEqual((pulled["state"], pulled["reason"]), ("cancelled", "unapproved"))
        kept = self.controller.input_for(PROJECT, 102)
        self.assertIn(kept["state"], ("waiting", "inserted"), "requeued with its approval")
        self.assertNotEqual(kept["batch_id"], head["id"])
        self.assertEqual(self.controller.store.row("tasks", {"id": task.task_id})["state"], "superseded")
        [escalated] = self.escalations("stalled-head-member-pulled")
        self.assertIn("TauCetiProject/TauCeti#101", escalated["detail"]["detail"])
        self.assertIn(f"refs/tauceti-queue/batches/{head['id']}/v{head['version']}", escalated["detail"]["kept"][0])
        comment = self.controller.store.row(
            "outbox", {"kind": "comment", "key": f"stalled-head-ejected:{pulled['id']}:{head['id']}"}
        )
        self.assertIn(escalated["detail"]["kept"][0], json.loads(comment["payload"])["body"])
        [entry] = self.controller.store.journal_entries("head-pulled")
        self.assertEqual((entry["detail"]["mode"], entry["detail"]["returned"]), ("member", 1))
        self.assertIsNone(self.controller._state("stalled_head_eject"))

    def test_a_crash_loop_withdraws_no_one_and_requeues_once(self):
        # Batch 506's repair task 1521 was given back 332 times as `KeyError: 'members'`: a worker bug,
        # not member 101's fault, although the CI finding names member 101.
        head = self.head_of_two()
        self.release(6, error="KeyError: 'members'")
        self.controller.tick()
        self.assertEqual(self.controller.store.row("batches", {"id": head["id"]})["state"], "removed")
        for number in (101, 102):
            self.assertNotEqual(self.controller.input_for(PROJECT, number)["state"], "cancelled", "none withdrawn")
        self.assertEqual(self.escalations("stalled-head-member-pulled"), [])
        [escalated] = self.escalations("stalled-head-requeued")
        self.assertIn("6 of the 6 events of the stall were worker crashes", escalated["detail"]["detail"])
        self.assertIn("KeyError", " ".join(escalated["detail"]["lines"]))
        # The crash loop comes back with the same members: Kim is told once and the head stays.
        again = self.fail_head()
        self.release(6, error="KeyError: 'members'")
        self.controller.tick()
        self.controller.tick()
        self.assertEqual(self.controller.store.row("batches", {"id": again["id"]})["state"], "head")
        self.assertEqual(len(self.escalations("stalled-head-not-requeued")), 1)
        self.assertEqual(len(self.escalations("stalled-head-requeued")), 1)
        for number in (101, 102):
            self.assertNotEqual(self.controller.input_for(PROJECT, number)["state"], "cancelled")

    def test_a_resumed_member_pull_withdraws_no_one_after_a_crash_found_since(self):
        # Recorded as a member pull, then cut short before the batch ended; a crash release found by the
        # resumed pass makes it a requeue that withdraws no one.
        head = self.head_of_two()
        self.release(5)
        task = self.release()
        with mock.patch.object(self.controller, "_dissolve_batch", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.controller.tick()
        self.assertEqual(self.controller._state("stalled_head_eject")["mode"], "member")
        claim = self.controller.store.rows("claims", {"task_id": task.task_id}, order="id DESC")[0]
        self.controller.store.update("claims", {"id": claim["id"]}, release_reason="artifacts_unavailable")
        self.controller.tick()
        self.assertEqual(self.controller.store.row("batches", {"id": head["id"]})["state"], "removed")
        for number in (101, 102):
            self.assertNotEqual(self.controller.input_for(PROJECT, number)["state"], "cancelled", "none withdrawn")
        self.assertEqual(self.escalations("stalled-head-member-pulled"), [])
        self.assertEqual(len(self.escalations("stalled-head-requeued")), 1)
        self.assertIsNone(self.controller._state("stalled_head_eject"))

    def test_a_full_log_parse_names_no_member(self):
        # `parse_log` stops at `MAX_FINDINGS`: a list that long may hide another member's failure.
        from tauceti_queue import diagnostics as diagnostics_module

        with mock.patch.object(diagnostics_module, "MAX_FINDINGS", 1):
            head = self.head_of_two()
            self.release(6)
            self.controller.tick()
        self.assertNotEqual(self.controller.input_for(PROJECT, 101)["state"], "cancelled", "none withdrawn")
        self.assertEqual(self.escalations("stalled-head-member-pulled"), [])
        [escalated] = self.escalations("stalled-head-requeued")
        self.assertIn("may hold more than its 1 findings", escalated["detail"]["detail"])
        self.assertEqual(self.controller.store.row("batches", {"id": head["id"]})["state"], "removed")

    def test_rejected_results_in_a_row_pull_the_member(self):
        head = self.head_of_two()
        for _ in range(6):
            task = self.controller.claim_task("repair-1", "admin-worker", worker_revision="a" * 40)
            # A chain that drops the members (its tip is the base) is rejected as `invalid-chain`.
            result = self.controller.submit_task(task.task_id, task.claim_token, head["base"], "")
            self.assertEqual(result.reason, "invalid-chain")
            self.controller.release_task(task.task_id, task.claim_token, "agent_failed", "not acceptable")
            self.clock.advance(1200)
        self.controller.tick()
        self.assertEqual(self.controller.store.row("batches", {"id": head["id"]})["state"], "removed")
        self.assertEqual(self.controller.input_for(PROJECT, 101)["state"], "cancelled")
        self.assertNotEqual(self.controller.input_for(PROJECT, 102)["state"], "cancelled")
        [escalated] = self.escalations("stalled-head-member-pulled")
        self.assertIn("given back or rejected 6 times", escalated["detail"]["cause"])

    def test_rejections_that_say_nothing_about_the_result_block_a_pull(self):
        head = self.head_of_two()
        for _ in range(6):
            task = self.controller.claim_task("repair-1", "admin-worker", worker_revision="a" * 40)
            self.controller.release_task(task.task_id, task.claim_token, "agent_failed", "not acceptable")
            result = self.controller.submit_task(task.task_id, task.claim_token, head["tip"], "")
            self.assertEqual(result.reason, "claim-superseded")
            self.clock.advance(1200)
        self.controller.tick()
        self.assertEqual(self.controller.store.row("batches", {"id": head["id"]})["state"], "removed")
        self.assertNotEqual(self.controller.input_for(PROJECT, 101)["state"], "cancelled")
        self.assertEqual(len(self.escalations("stalled-head-requeued")), 1)

    def test_one_infrastructure_release_in_the_stall_blocks_a_pull(self):
        head = self.head_of_two()
        self.release(5)
        self.release(1, reason="artifacts_unavailable", error="the build cache is unreachable")
        self.controller.tick()
        self.assertEqual(self.controller.store.row("batches", {"id": head["id"]})["state"], "removed")
        self.assertNotEqual(self.controller.input_for(PROJECT, 101)["state"], "cancelled")
        self.assertEqual(len(self.escalations("stalled-head-requeued")), 1)

    def test_timeouts_are_not_judgement(self):
        head = self.head_of_two()
        self.release(6, error="the agent session timed out after 60 minutes")
        self.controller.tick()
        self.assertEqual(self.controller.store.row("batches", {"id": head["id"]})["state"], "removed")
        self.assertNotEqual(self.controller.input_for(PROJECT, 101)["state"], "cancelled")

    def test_the_latest_checkpoint_names_the_member(self):
        head = self.head_of_two(module="TauCeti.Elsewhere")
        task = self.controller.claim_task("repair-1", "admin-worker", worker_revision="a" * 40)
        notes = {"repair_checkpoint": [{"kind": "lint", "module": "TauCeti.B", "message": "x"}]}
        self.controller.submit_task(task.task_id, task.claim_token, task.tip, json.dumps(notes), checkpoint=True)
        self.clock.advance(1200)
        self.release(6)
        self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, 102)["state"], "cancelled")
        self.assertNotEqual(self.controller.input_for(PROJECT, 101)["state"], "cancelled")
        self.assertEqual(self.controller.store.row("batches", {"id": head["id"]})["state"], "removed")

    def test_a_stall_no_member_explains_requeues_every_member_once(self):
        head = self.head_of_two(module="TauCeti.Elsewhere")
        self.release(6)
        self.controller.tick()
        self.assertEqual(self.controller.store.row("batches", {"id": head["id"]})["state"], "removed")
        for number in (101, 102):
            self.assertNotEqual(self.controller.input_for(PROJECT, number)["state"], "cancelled", "none withdrawn")
        [escalated] = self.escalations("stalled-head-requeued")
        self.assertIn("no one member explains the stall", escalated["detail"]["detail"])
        self.assertIn("names 0 members", escalated["detail"]["detail"])
        self.assertTrue(any("stalled-head-requeued" in a for a in self.controller.status()["alerts"]))
        # The same members form the next head, which stalls the same way: it is reported once and kept.
        again = self.fail_head()
        self.assertNotEqual(again["id"], head["id"])
        self.release(6)
        self.controller.tick()
        self.controller.tick()
        self.assertEqual(self.controller.store.row("batches", {"id": again["id"]})["state"], "head")
        self.assertEqual(len(self.escalations("stalled-head-not-requeued")), 1)
        self.assertEqual(len(self.escalations("stalled-head-requeued")), 1)
        self.release()  # the repair goes on

    def test_an_infrastructure_finding_names_no_member(self):
        head = self.head_of_two()
        task = self.controller._open_task(head)
        findings = [*json.loads(task["diagnostics"]), {"kind": "infrastructure", "message": "lost runner"}]
        self.controller.store.update("tasks", {"id": task["id"]}, diagnostics=json.dumps(findings))
        member, why = self.controller._stalled_member(head, self.controller._open_task(head))
        self.assertIsNone(member)
        self.assertIn("infrastructure", why)

    def test_a_conflict_or_policy_rejection_names_its_pr_and_findings_must_agree(self):
        head = self.head_of_two()
        task = self.controller._open_task(head)
        a = next(m for m in self.controller._members(head["id"]) if m["number"] == 101)

        def named(*findings):
            self.controller.store.update("tasks", {"id": task["id"]}, diagnostics=json.dumps(list(findings)))
            member, _ = self.controller._stalled_member(head, self.controller._open_task(head))
            return member and member["number"]

        last = self.controller._members(head["id"])[-1]
        self.assertEqual(named({"kind": "conflict", "source_pr": last["source_pr"], "paths": ["x"]}), last["number"])
        policy = {"kind": "policy", "source_pr": 101, "module": "", "member_head": a["accepted_head"]}
        self.assertEqual(named(policy), 101)
        # The same number on another forge (another accepted head), or no head at all, names no member.
        self.assertIsNone(named(dict(policy, member_head="f" * 40)))
        self.assertIsNone(named({"kind": "policy", "source_pr": 101, "module": ""}))
        self.assertIsNone(named(dict(policy, source_forge="forgejo:https://forge.invalid")), "a Forgejo rejection")
        self.assertEqual(named({"kind": "audit", "module": "TauCeti.B", "message": "dup"}), 102)
        self.assertIsNone(
            named({"kind": "compiler", "module": "TauCeti.A", "message": "x"}, {"kind": "lint", "module": "TauCeti.B"})
        )
        self.assertIsNone(named({"kind": "admission_predictions", "records": []}), "context names no failure")

    def test_a_checkpoint_on_a_rewritten_chain_names_no_member_by_file(self):
        head = self.head_of_two(module="TauCeti.Elsewhere")
        task = self.controller.claim_task("repair-1", "admin-worker", worker_revision="a" * 40)
        notes = {"repair_checkpoint": [{"kind": "lint", "module": "TauCeti.B", "message": "x"}]}
        self.controller.submit_task(task.task_id, task.claim_token, task.tip, json.dumps(notes), checkpoint=True)
        checkpoint = self.controller.store.row("submissions", {"task_id": task.task_id}, order="id DESC")
        self.controller.store.update("submissions", {"id": checkpoint["id"]}, tip="e" * 40)
        member, why = self.controller._stalled_member(head, self.controller._open_task(head))
        self.assertIsNone(member)
        self.assertIn("rewritten chain", why)

    def test_a_rebase_conflict_against_an_earlier_main_names_no_member(self):
        head = self.head_of_two()
        task = self.controller._open_task(head)
        b = next(m for m in self.controller._members(head["id"]) if m["number"] == 102)
        self.controller.store.update(
            "tasks",
            {"id": task["id"]},
            kind="rebase_conflict",
            onto="d" * 40,
            diagnostics=json.dumps([{"kind": "conflict", "source_pr": b["source_pr"], "paths": ["x"]}]),
        )
        member, why = self.controller._stalled_member(head, self.controller._open_task(head))
        self.assertIsNone(member)
        self.assertIn("earlier `main`", why)

    def test_a_rebase_conflict_names_only_the_last_member(self):
        head = self.head_of_two()
        task = self.controller._open_task(head)
        a, b = self.controller._members(head["id"])
        self.controller.store.update(
            "tasks", {"id": task["id"]}, kind="rebase_conflict", onto=self.controller._canonical
        )

        def named(member):
            finding = {"kind": "conflict", "source_pr": member["source_pr"], "paths": ["x"]}
            self.controller.store.update("tasks", {"id": task["id"]}, diagnostics=json.dumps([finding]))
            found, why = self.controller._stalled_member(head, self.controller._open_task(head))
            return found and found["number"], why

        self.assertEqual(named(b)[0], b["number"])
        found, why = named(a)
        self.assertIsNone(found, "a later member may be the one still conflicting")
        self.assertIn("not the last member", why)

    def test_a_full_checkpoint_names_no_member(self):
        head = self.head_of_two(module="TauCeti.Elsewhere")
        task = self.controller.claim_task("repair-1", "admin-worker", worker_revision="a" * 40)
        notes = {"repair_checkpoint": [{"kind": "lint", "module": "TauCeti.B", "message": str(i)} for i in range(20)]}
        self.controller.submit_task(task.task_id, task.claim_token, task.tip, json.dumps(notes), checkpoint=True)
        member, why = self.controller._stalled_member(head, self.controller._open_task(head))
        self.assertIsNone(member)
        self.assertIn("more than its 20 findings", why)

    def test_requeues_add_to_the_memory_and_forget_finished_inputs(self):
        self.approve(101, {"TauCeti/A.lean": "a\n"})
        self.approve(102, {"TauCeti/B.lean": "b\n"})
        self.approve(103, {"TauCeti/C.lean": "c\n"})
        first, second, third = (self.controller.input_for(PROJECT, n)["id"] for n in (101, 102, 103))
        with self.controller.store.transaction():
            self.controller._remember_requeued(7, [first, second])
            self.controller._remember_requeued(8, [third])
        self.assertEqual(self.controller._requeued_inputs(), {first: 7, second: 7, third: 8})
        self.controller.store.update("inputs", {"id": second}, state="cancelled", reason="unapproved")
        with self.controller.store.transaction():
            self.controller._remember_requeued(9, [])
        self.assertEqual(self.controller._requeued_inputs(), {first: 7, third: 8})

    def test_by_default_an_ordinary_head_is_never_ejected(self):
        self.assertIs(DEFAULT_SETTINGS["stalled_head_eject_ordinary"], False)
        self.controller.set_setting("stalled_head_eject_ordinary", False, "t")  # setUp turned it on
        head = self.head_of_two()
        self.release(8)
        self.controller.tick()
        self.assertEqual(self.controller.store.journal_entries("stalled-head-eject"), [])
        self.assertEqual(self.controller.store.row("batches", {"id": head["id"]})["state"], "head")


class EjectFromHead(ControllerCase):
    """`gerat eject` on the PR that blocks an ordinary head pulls it out: the batch ends, its other
    members wait again with their approvals, and the PR is withdrawn as `r-` would withdraw it."""

    def setUp(self):
        super().setUp()
        self.github.ci_policy = lambda *_: ("fail", [{"kind": "compiler", "module": "TauCeti.A", "message": "boom"}])
        self.approve(101, {"TauCeti/A.lean": "a\n"})
        self.approve(102, {"TauCeti/B.lean": "b\n"})
        self.approve(103, {"TauCeti/C.lean": "c\n"})
        self.controller.tick()
        self.github.complete_runs()
        self.controller.handle_event("status", {"sha": self.github.runs[0].head_sha, "context": "build"})
        self.controller.tick()
        self.head = self.controller._head()
        self.assertEqual(len(self.controller._members(self.head["id"])), 3)

    def test_pulls_the_pr_and_requeues_the_others_in_order(self):
        claim = self.controller.claim_task("repair-1", "admin-worker", worker_revision="a" * 40)
        result = self.controller.eject_from_head(PROJECT, 102, "kim")
        self.assertTrue(result["ejected"])
        self.assertEqual((result["batch_id"], result["returned"], result["withdrawn"]), (self.head["id"], 2, True))
        self.assertIn(f"refs/tauceti-queue/batches/{self.head['id']}/v{self.head['version']}", result["kept"][0])
        self.assertEqual(self.controller.store.row("batches", {"id": self.head["id"]})["state"], "removed")
        row = self.controller.input_for(PROJECT, 102)
        self.assertEqual((row["state"], row["reason"]), ("cancelled", "unapproved"))
        waiting = [r["number"] for r in self.controller._waiting()]
        self.assertEqual(waiting, [101, 103], "the others wait again in their original order")
        released = self.controller.store.row("claims", {"token": claim.claim_token})
        self.assertEqual(released["release_reason"], "superseded")
        [entry] = self.controller.store.journal_entries("head-pulled")
        self.assertEqual((entry["detail"]["actor"], entry["detail"]["mode"]), ("kim", "member"))
        self.assertEqual(self.escalations(), [], "an operator's pull is not escalated")
        self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, 101)["state"], "inserted", "the queue moves on")
        self.assertEqual(self.controller.input_for(PROJECT, 102)["state"], "cancelled")

    def escalations(self):
        return self.controller.store.journal_entries("escalated")

    def test_refused_for_a_pr_outside_the_head(self):
        self.approve(104, {"TauCeti/D.lean": "d\n"})
        self.assertEqual(self.controller.eject_from_head(PROJECT, 104, "kim"), {"ejected": False, "reason": "not-head"})
        self.assertEqual(self.controller.eject_from_head(PROJECT, 999, "kim"), {"ejected": False, "reason": "not-head"})
        self.assertEqual(self.controller._head()["id"], self.head["id"])

    def test_refused_while_the_head_is_landing(self):
        refused = {"ejected": False, "reason": "landing"}
        # A pass for the head's exact tip on the current `main`.
        attempt = self.controller._current_attempt(self.head)
        self.controller.store.update("ci_attempts", {"id": attempt["id"]}, outcome="pass")
        self.assertEqual(self.controller.eject_from_head(PROJECT, 101, "kim"), refused)
        self.controller.store.update("ci_attempts", {"id": attempt["id"]}, outcome="source-failure")
        # A pending promotion.
        with self.controller.store.transaction():
            self.controller._enqueue(
                "promote", f"promote:{self.head['id']}:{self.head['version']}:{self.head['tip']}", {}
            )
        self.assertEqual(self.controller.eject_from_head(PROJECT, 101, "kim"), refused)
        self.controller.store.update("outbox", {"kind": "promote"}, state="done")
        # A landing observed on `main` being recorded while the controller lock is free.
        self.controller._recording_landing = self.head["id"]
        self.assertEqual(self.controller.eject_from_head(PROJECT, 101, "kim"), refused)
        self.controller._recording_landing = None
        # A fetch of `main` that already holds the head's tip, not yet observed by a pass.
        before = run_git(self.controller.clone, "rev-parse", self.controller._canonical_ref()).strip()
        run_git(self.controller.clone, "update-ref", self.controller._canonical_ref(), self.head["tip"])
        self.assertEqual(self.controller.eject_from_head(PROJECT, 101, "kim"), refused)
        run_git(self.controller.clone, "update-ref", self.controller._canonical_ref(), before)
        self.assertEqual(self.controller.input_for(PROJECT, 101)["state"], "inserted")
        self.assertTrue(self.controller.eject_from_head(PROJECT, 101, "kim")["ejected"])

    def test_a_pull_cut_short_is_finished_by_the_next_pass(self):
        with mock.patch.object(self.controller, "_withdraw", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.controller.eject_from_head(PROJECT, 101, "kim")
        self.assertEqual(self.controller.store.row("batches", {"id": self.head["id"]})["state"], "removed")
        self.assertEqual(self.controller.eject_from_head(PROJECT, 102, "kim"), {"ejected": False, "reason": "busy"})
        self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, 101)["state"], "cancelled")
        self.assertNotEqual(self.controller.input_for(PROJECT, 102)["state"], "cancelled")
        self.assertIsNone(self.controller._state("stalled_head_eject"))
        self.assertEqual(len(self.controller.store.journal_entries("head-pulled")), 1)


class EditSummary(ControllerCase):
    def test_a_long_diff_is_capped_with_a_note_and_the_commit_link(self):
        self.github.ci_policy = lambda *_: ("fail", [{"kind": "compiler", "module": "Long.lean", "message": "boom"}])
        self.approve(101, {"Long.lean": "".join(f"line {i}\n" for i in range(500))})
        self.controller.tick()
        self.github.complete_runs()
        self.controller.handle_event("status", {"sha": self.github.runs[0].head_sha, "context": "build"})
        self.controller.tick()
        agent = ScriptedAgent(
            "agent",
            "admin-worker",
            self.repo,
            self.root / "agent",
            lambda task: {
                f"{PROJECT}#101": Resolution(
                    {"Long.lean": "".join(f"changed {i}\n" for i in range(500))}, explanation="Rewrote every line."
                )
            },
        )
        self.assertTrue(agent.run(self.controller).accepted)
        head = self.controller.store.row("batches", {"state": "head"})
        member = self.controller.members(head["id"])[0]
        text = self.controller.member_comment(head, member)
        self.assertIn("The diff is 1005 lines; the first 400 are shown.", text)
        self.assertIn(f"[the landed commit](https://github.com/{PROJECT}/commit/{member['commit_sha']})", text)
        self.assertEqual(text.count("\n-line "), 395)

    def test_an_empty_commit_names_no_landed_pr(self):
        head, _ = self.approve(101, {"A.lean": "a\n"})
        base = self.repo.main_sha()
        member = chain.Member(PROJECT, 101, head, title="Change 101")
        built = chain.build(self.repo.clone, base, [member], chain_id="t")
        empty = chain.commit_tree(
            self.repo.clone,
            chain.tree_of(self.repo.clone, built.tip),
            built.tip,
            chain.read_commit(self.repo.clone, built.tip).message.replace("#101", "#102"),
            ("a", "a@example.invalid"),
        )
        self.assertEqual(chain.landed_prs(self.repo.clone, base, empty), {f"{PROJECT}#101": built.tip})


class StatusShape(ControllerCase):
    def test_unclaimed_head_task_stalls_without_being_masked_by_other_admissions(self):
        self.failing_head()
        task = self.controller.status()["head"]["task"]
        interval = self.controller.setting("stall_interval_seconds")
        self.clock.advance(interval - 1)
        self.assertIsNone(self.controller.status()["head"]["stall"])
        self.clock.advance(1)
        stalled = self.controller.status()
        self.assertEqual(
            stalled["head"]["stall"],
            {
                "kind": "task_unclaimed",
                "since": task["created_at"] + interval,
                "silence_seconds": interval,
                "phase": "repair",
            },
        )
        self.assertEqual(stalled["alerts"], [])
        self.approve(102, {"Unrelated.lean": "more work\n"})
        self.controller.tick()
        self.clock.advance(interval)
        stalled = self.controller.status()
        self.assertEqual(stalled["head"]["task"]["task_id"], task["task_id"])
        self.assertEqual(stalled["head"]["stall"]["silence_seconds"], 2 * interval)
        self.assertTrue(any(" unclaimed for " in alert for alert in stalled["alerts"]))

    def test_claim_clears_unclaimed_stall_and_expiry_uses_ownership_end_before_cleanup(self):
        self.failing_head()
        interval = self.controller.setting("stall_interval_seconds")
        self.clock.advance(2 * interval)
        self.assertIsNotNone(self.controller.status()["head"]["stall"])
        task = self.controller.claim_task("repair-worker", "admin-worker")
        self.assertIsNotNone(task)
        self.assertIsNone(self.controller.status()["head"]["stall"])
        self.assertEqual(self.controller.status()["alerts"], [])
        self.clock.advance(task.expires_at - self.clock() + interval - 1)
        self.assertIsNone(self.controller.status()["head"]["stall"])
        self.clock.advance(1)
        stalled = self.controller.status()["head"]["stall"]
        self.assertEqual(stalled["since"], task.expires_at + interval)
        self.assertEqual(stalled["silence_seconds"], interval)
        self.clock.advance(interval)
        self.controller._expire_claims(self.clock())
        # Cleanup is late; it must not restart the timer at released_at.
        stalled = self.controller.status()["head"]["stall"]
        self.assertEqual(stalled["since"], task.expires_at + interval)
        self.assertEqual(stalled["silence_seconds"], 2 * interval)

    def test_released_task_wait_starts_at_release_not_the_future_lease_expiry(self):
        self.failing_head()
        task = self.controller.claim_task("repair-worker", "admin-worker")
        self.clock.advance(10)
        self.controller.release_task(task.task_id, task.claim_token, "worker-stopped")
        released_at = self.clock()
        interval = self.controller.setting("stall_interval_seconds")
        self.clock.advance(interval)
        stalled = self.controller.status()["head"]["stall"]
        self.assertEqual(stalled["since"], released_at + interval)
        self.assertEqual(stalled["silence_seconds"], interval)

    def test_status_is_json_serialisable_and_stable_when_empty(self):
        status = self.controller.status()
        json.dumps(status)
        self.assertEqual(status["schema"], "tauceti-queue.status/v1")
        self.assertEqual(status["service"]["revision"], "fixture")
        self.assertEqual(status["service"]["started_at"], self.clock())
        self.assertEqual(
            set(status),
            {
                "schema",
                "repository",
                "canonical_branch",
                "canonical_sha",
                "service",
                "settings",
                "publication_enabled",
                "inference_hold",
                "pending_input_numbers",
                "waiting",
                "open_batch",
                "open_batches",
                "sealed_successor",
                "head",
                "emergency",
                "bump_auto",
                "external_head",
                "approvals",
                "admission",
                "anticipated",
                "tasks",
                "outbox",
                "reasons",
                "alerts",
                "stuck_heads",
                "escalations",
                "loop_termination",
                "counters",
                "head_cycle_seconds",
                "insertion_passes",
                "max_passes_waited",
            },
        )
        self.assertIsNone(status["head"])
        self.assertIsNone(status["external_head"])
        self.assertEqual(status["pending_input_numbers"], [])
        self.assertEqual(
            status["emergency"], {"enabled": False, "evict": False, "batch": None, "queued": [], "cancel_intents": []}
        )
        self.assertEqual(
            status["bump_auto"],
            {
                "enabled": False,
                "toolchain": False,
                "blocked": False,
                "window_utc": [14, 18],
                "active": None,
                "last": None,
                "waiting": None,
            },
        )
        self.assertEqual(status["approvals"], {"webhook": 0, "polled": 0, "revoked_by_poll": 0, "last_poll": None})
        self.assertEqual(status["waiting"]["count"], 0)
        self.approve(101, {"A.lean": "a\n"})
        self.clock.advance(30)
        status = self.controller.status()
        self.assertEqual((status["waiting"]["count"], status["waiting"]["oldest_age_seconds"]), (1, 30))
        self.controller.tick()
        status = self.controller.status()
        self.assertEqual(status["head"]["stage"], "ci")
        self.assertEqual(status["head"]["size"], 1)
        self.assertEqual(status["open_batch"]["size"], 0)
        self.assertEqual(status["head"]["ci"]["dispatch_id"], "dispatch-1")
        json.dumps(status)

    def test_recover_releases_controller_claims_and_returns_reservations(self):
        self.approve(101, {"A.lean": "a\n"})
        row = self.controller.inputs()[0]
        self.controller.store.update("inputs", {"id": row["id"]}, state="reserved")
        batch = self.controller._create_open_batch(self.repo.main_sha(), self.clock())
        self.controller._take_claim(batch, "insert", self.clock())
        self.controller.store.update("claims", {"batch_id": batch["id"]}, worker="controller")
        report = self.controller.recover()
        self.assertEqual((report["released_claims"], report["returned_reservations"]), (1, 1))
        self.assertEqual(self.controller.inputs()[0]["state"], "waiting")
        self.assertEqual(self.controller.store.row("claims", {"batch_id": batch["id"]})["release_reason"], "restart")


class TickBudget(ControllerCase):
    """One tick's work is bounded by wall time so the controller lock is not held for minutes."""

    def inserted(self):
        return sorted(row["number"] for row in self.controller.inputs() if row["state"] == "inserted")

    def test_insertion_stops_at_the_probe_budget_and_resumes_next_tick_without_starving(self):
        self.controller.set_setting("insertion_probe_budget_seconds", 0, "t")  # one probe per tick
        numbers = [101, 102, 103, 104]
        for number in numbers:
            self.approve(number, {f"F{number}.lean": f"{number}\n"})
        wake = self.controller.wake_event()
        wake.clear()
        reasons = self.controller.tick()
        self.assertEqual(len(self.inserted()), 1, "the budget stops the pass after the first probe")
        self.assertIn("insertion paused after 1 probes (budget)", reasons)
        self.assertTrue(wake.is_set(), "a budget stop wakes the loop for the next tick")
        self.assertFalse(
            [e for e in self.controller.store.journal_entries() if "paus" in e["kind"]], "no journal per stop"
        )
        for expected in (2, 3, 4):
            reasons = self.controller.tick()
            self.assertEqual(len(self.inserted()), expected, "each tick continues where the last stopped")
        self.assertEqual(self.inserted(), numbers, "every input is inserted; the budget starves nobody")
        self.assertFalse(any("(budget)" in reason for reason in reasons))
        self.assertEqual(len([r for r in self.controller.inputs() if r["state"] == "waiting"]), 0)

    def test_outbox_drain_stops_at_its_budget_and_wakes_the_loop(self):
        self.controller.set_setting("outbox_drain_budget_seconds", 0, "t")  # one operation per drain
        for number in (101, 102):
            self.approve(number, {f"F{number}.lean": "x\n"})  # two retained input refs, pushed as one batch
        self.controller._enqueue("labels", "labels:101", {"number": 101, "add": ["queued"], "remove": []})
        self.controller.wake_event().clear()
        self.controller._reasons = []
        self.controller._drain_outbox(self.clock())
        pending = self.controller.store.rows("outbox", {"state": "pending"})
        self.assertEqual([entry["kind"] for entry in pending], ["labels"])
        self.assertIn("outbox drain paused with 1 entries pending (budget)", self.controller._reasons)
        self.assertTrue(self.controller.wake_event().is_set())
        self.controller._drain_outbox(self.clock())
        self.assertEqual(self.controller.store.count("outbox", {"state": "pending"}), 0)


class OutboxBatching(ControllerCase):
    def test_control_operations_run_ahead_of_landing_notifications_within_the_drain_budget(self):
        self.controller.set_setting("outbox_drain_budget_seconds", 0, "t")
        self.controller._enqueue("comment", "old-comment", {})
        self.controller._enqueue("labels", "old-labels", {})
        control = ["mixed-sync", "cancel_run", "retry_status_delivery", "promote"]
        for kind in control:
            self.controller._enqueue(kind, kind, {})
        performed = []

        def perform(kind, payload, now):
            performed.append(kind)
            return "done"

        self.controller._perform = perform
        for length in range(1, 7):
            self.controller._drain_outbox(self.clock())
            self.assertEqual(len(performed), length, "the one-operation drain budget is preserved")
        self.assertEqual(performed, [*control, "comment", "labels"])
        self.assertEqual(self.controller.store.count("outbox", {"state": "pending"}), 0)

    def drained_keys(self, drains):
        """The outbox keys performed by `drains` drains, in order (`_perform` stubbed)."""
        self.controller._perform = lambda kind, payload, now: "done"
        keys = []
        for _ in range(drains):
            before = {e["id"]: e["key"] for e in self.controller.store.rows("outbox", {"state": "pending"})}
            self.controller._drain_outbox(self.clock())
            after = {e["id"] for e in self.controller.store.rows("outbox", {"state": "pending"})}
            keys += [key for id_, key in sorted(before.items()) if id_ not in after]
        return keys

    def test_a_membership_label_overtakes_a_landing_and_sweep_burst(self):
        # Issue 1320: a landing enqueues each member's comment and close and the sweep one refresh per
        # followed input; `bors-staging` for a PR inserted just after waited behind all of them.
        self.controller.set_setting("outbox_drain_budget_seconds", 0, "t")  # one entry per drain
        for input_id in (1, 2, 3):
            self.controller._enqueue("status_notice", f"status-notice:{input_id}:sweep:d", {"input_id": input_id})
        self.controller._enqueue("comment", "landed-comment:7:101", {"number": 101})
        self.controller._enqueue("close_pr", "landed-close:7:101", {"number": 101})
        self.controller._enqueue("status_notice", "status-notice:4:inserted:8", {"input_id": 4})
        self.controller._enqueue("labels", "member-label:8:104:4", {"number": 104, "add": ["bors-staging"]})
        self.controller._enqueue("promote", "promote:7", {})
        self.assertEqual(
            self.drained_keys(8),
            [
                "promote:7",
                "member-label:8:104:4",
                "landed-comment:7:101",
                "status-notice:1:sweep:d",  # one refresh in OUTBOX_SWEEP_SHARE, across drains
                "landed-close:7:101",
                "status-notice:4:inserted:8",
                "status-notice:2:sweep:d",
                "status-notice:3:sweep:d",
            ],
        )

    def test_a_membership_label_keeps_its_place_behind_its_own_prs_older_entries(self):
        # An older removal (here backing off after a failure, so not due) or comment for the same PR
        # must still run first, or a re-inserted PR would lose `bors-staging`.
        self.controller.set_setting("outbox_drain_budget_seconds", 0, "t")
        self.controller._enqueue("comment", "other:200", {"number": 200})
        self.controller._enqueue("labels", "withdrawn-labels:3", {"number": 104, "remove": ["bors-staging"]})
        removal = self.controller.store.row("outbox", {"key": "withdrawn-labels:3"})
        self.controller.store.update("outbox", {"id": removal["id"]}, next_attempt_at=self.clock() + 600)
        self.controller._enqueue("labels", "member-label:9:104:4", {"number": 104, "add": ["bors-staging"]})
        self.controller._enqueue("labels", "member-label:9:105:5", {"number": 105, "add": ["bors-staging"]})
        self.assertEqual(self.drained_keys(3), ["member-label:9:105:5", "other:200", "member-label:9:104:4"])
        self.assertEqual(
            [e["key"] for e in self.controller.store.rows("outbox", {"state": "pending"})], ["withdrawn-labels:3"]
        )

    def test_sweep_refreshes_are_not_starved_by_a_steady_stream_of_other_entries(self):
        self.controller.set_setting("outbox_drain_budget_seconds", 0, "t")
        self.controller._enqueue("status_notice", "status-notice:1:sweep:d", {"input_id": 1})
        keys = []
        for number in range(8):
            self.controller._enqueue("comment", f"comment:{number}", {"number": 300 + number})
            keys += self.drained_keys(1)
        self.assertEqual(keys.index("status-notice:1:sweep:d"), 3, "the fourth slot goes to the refresh")

    def retains(self, state):
        return self.controller.store.rows("outbox", {"kind": "retain_ref", "state": state}, order="id")

    def test_retained_refs_are_pushed_in_one_batch(self):
        heads = {number: self.approve(number, {f"F{number}.lean": "x\n"})[0] for number in (101, 102, 103)}
        self.github.calls.clear()
        self.controller._drain_outbox(self.clock())
        batched = [args for name, args in self.github.calls if name == "update_refs"]
        expected = tuple(
            (self.controller.input_ref(number, heads[number]), heads[number]) for number in (101, 102, 103)
        )
        self.assertEqual(batched, [(expected,)], "the three retained refs go to GitHub in one push")
        self.assertEqual(self.retains("pending"), [])
        self.assertEqual([entry["result"] for entry in self.retains("done")], ["retained"] * 3)
        for number, head in heads.items():
            self.assertEqual(self.repo.rev_parse(self.controller.input_ref(number, head)), head)

    def test_a_failed_batch_falls_back_to_single_pushes(self):
        heads = {number: self.approve(number, {f"F{number}.lean": "x\n"})[0] for number in (101, 102)}
        self.github.calls.clear()
        self.github.fail_next["update_refs"] = 1
        self.github.fail_next["update_ref"] = 1  # the first single push fails too; the second must still go
        self.controller._drain_outbox(self.clock())
        names = [name for name, _ in self.github.calls]
        self.assertEqual(names, ["update_refs", "update_ref", "update_ref"])
        pending = self.retains("pending")
        self.assertEqual(
            [(entry["attempts"], loads(entry["payload"], {})["sha"]) for entry in pending], [(1, heads[101])]
        )
        self.assertEqual([loads(entry["payload"], {})["sha"] for entry in self.retains("done")], [heads[102]])
        self.assertEqual(self.repo.rev_parse(self.controller.input_ref(102, heads[102])), heads[102])

    def test_a_single_retained_ref_is_pushed_alone(self):
        self.approve(101, {"F101.lean": "x\n"})
        self.github.calls.clear()
        self.controller._drain_outbox(self.clock())
        self.assertEqual([name for name, _ in self.github.calls], ["update_ref"])


class StatusSnapshot(ControllerCase):
    def hold_lock(self):
        """Hold the controller lock from another thread until the returned event is set."""
        held = threading.Event()
        release = threading.Event()

        def hold():
            with self.controller._lock:
                held.set()
                release.wait(60)

        thread = threading.Thread(target=hold)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(release.set)
        self.assertTrue(held.wait(5))
        return release

    def test_status_serves_the_last_snapshot_while_a_tick_holds_the_lock(self):
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        release = self.hold_lock()
        started = time.monotonic()
        status = self.controller.status(wait=0.2)
        # The lock is held for a minute; the margin over the 0.2 s wait is for a loaded runner.
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual((status["snapshot"], status["head"]["size"]), (True, 1), "the snapshot the tick took")
        self.assertGreaterEqual(status["stale_seconds"], 0)
        json.dumps(status)
        self.controller._status_snapshot = None
        status = self.controller.status(wait=0.2)
        self.assertEqual((status["snapshot"], status["stale_seconds"], status["schema"]), (True, None, STATUS_SCHEMA))
        release.set()
        live = self.controller.status()
        self.assertNotIn("snapshot", live, "with the lock free, status is read live")
        self.assertEqual(live["head"]["size"], 1)

    def test_operator_actions_refresh_the_snapshot(self):
        self.controller.tick()
        self.approve(101, {"A.lean": "a\n"})
        self.controller.set_setting("insertion_age_window", 4, "t")
        self.hold_lock()
        status = self.controller.status(wait=0.2)
        self.assertEqual((status["waiting"]["count"], status["settings"]["insertion_age_window"]), (1, 4))


class WorkerEndpointsDuringTick(ControllerCase):
    """A tick's GitHub I/O runs without the controller lock, and worker requests go ahead of the tick."""

    def slow_comments(self, delay):
        """Make each `post_comment` take `delay` seconds; returns an event set once the first call starts."""
        started = threading.Event()
        original = self.github.post_comment

        def slow(*args, **kwargs):
            started.set()
            time.sleep(delay)
            return original(*args, **kwargs)

        self.github.post_comment = slow
        return started

    def test_a_renewal_answers_while_a_tick_drains_many_entries_through_a_slow_github(self):
        self.failing_head()
        task = self.controller.claim_task("worker-1", "admin-worker")
        self.controller.set_setting("outbox_drain_budget_seconds", 600, "t")
        entries = 30
        for index in range(entries):
            self.controller._enqueue(
                "comment", f"comment:{index}", {"number": 101, "body": f"landed {index}", "marker": f"m{index}"}
            )
        self.github.fail_next["post_comment"] = 1  # the first entry fails and is retried as before
        started = self.slow_comments(0.1)
        tick = threading.Thread(target=self.controller.tick)
        tick.start()
        self.addCleanup(tick.join)
        self.assertTrue(started.wait(5))
        latencies = []
        for _ in range(3):
            began = time.monotonic()
            expires = self.controller.renew_task(task.task_id, task.claim_token)
            latencies.append(time.monotonic() - began)
            time.sleep(0.2)
        self.assertTrue(tick.is_alive(), "the renewals were answered while the drain was still running")
        self.assertLess(max(latencies), 1.0, "a renewal waits for one entry at most, not the whole drain")
        self.assertEqual(expires, self.clock() + self.controller.setting("claim_ttl_seconds"))
        tick.join(30)
        self.assertFalse(tick.is_alive())
        keys = {f"comment:{index}" for index in range(entries)}
        rows = [row for row in self.controller.store.rows("outbox", {"kind": "comment"}) if row["key"] in keys]
        done = [row for row in rows if row["state"] == "done"]
        pending = [row for row in rows if row["state"] == "pending"]
        self.assertEqual(len(done), entries - 1, "the drain completes")
        self.assertEqual([(row["key"], row["attempts"]) for row in pending], [("comment:0", 1)])
        self.assertGreater(pending[0]["next_attempt_at"], self.clock(), "the failed entry backs off")
        self.clock.advance(self.controller.setting("outbox_retry_seconds"))
        self.controller._drain_outbox(self.clock())
        self.assertEqual(self.controller.store.row("outbox", {"key": "comment:0"})["state"], "done")

    def test_a_renewal_kept_waiting_past_the_expiry_still_extends_the_claim(self):
        self.controller.set_setting("repair_concurrency", 2, "t")
        self.failing_head()
        task = self.controller.claim_task("worker-1", "admin-worker")
        held = threading.Event()
        proceed = threading.Event()
        answer = {}

        def busy_tick():
            with self.controller._lock:
                held.set()
                proceed.wait(10)
                self.controller._expire_claims(self.clock())  # the tick sees the claim past its expiry
                answer["active_task_claims"] = len(self.controller._active_task_claims())
                answer["active_batch_claims"] = len(self.controller._active_claims(task.batch_id))
                # Another endpoint may get the lock before the already-waiting renewal.
                answer["replacement"] = self.controller.claim_task("worker-2", "admin-worker")

        holder = threading.Thread(target=busy_tick)
        holder.start()
        self.addCleanup(holder.join)
        self.assertTrue(held.wait(5))
        renewal = threading.Thread(
            target=lambda: answer.update(expires=self.controller.renew_task(task.task_id, task.claim_token))
        )
        renewal.start()
        deadline = time.monotonic() + 5
        while not self.controller._lock.waiting() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.controller._lock.waiting(), 1, "the renewal arrived before the expiry and waits")
        self.clock.advance(self.controller.setting("claim_ttl_seconds") + 60)
        proceed.set()
        renewal.join(5)
        holder.join(5)
        self.assertFalse(renewal.is_alive())
        self.assertFalse(holder.is_alive())
        self.assertEqual((answer.get("active_task_claims"), answer.get("active_batch_claims")), (1, 1))
        self.assertIsNone(answer.get("replacement"), "a timely renewal retains its batch even before extension")
        self.assertEqual(answer.get("expires"), self.clock() + self.controller.setting("claim_ttl_seconds"))
        claim = self.controller.store.row("claims", {"token": task.claim_token})
        self.assertIsNone(claim["released_at"], "the waiting renewal kept the claim")
        self.clock.advance(self.controller.setting("claim_ttl_seconds") + 1)
        with self.assertRaises(TaskError) as caught:
            self.controller.renew_task(task.task_id, task.claim_token)
        self.assertEqual(caught.exception.code, "claim-expired", "a renewal arriving after the expiry is refused")

    def test_priority_acquirers_go_ahead_of_ordinary_waiters(self):
        lock = ControllerLock()
        order = []
        lock.acquire()
        ordinary = threading.Thread(target=lambda: (lock.acquire(), order.append("tick"), lock.release()))
        ordinary.start()
        time.sleep(0.1)

        def worker():
            with lock.priority():
                order.append("worker")

        priority = threading.Thread(target=worker)
        priority.start()
        deadline = time.monotonic() + 5
        while not lock.waiting() and time.monotonic() < deadline:
            time.sleep(0.01)
        lock.release()
        ordinary.join(5)
        priority.join(5)
        self.assertEqual(order, ["worker", "tick"])
        lock.acquire()
        lock.acquire()  # reentrant
        with lock.unlocked():
            other = threading.Thread(target=lambda: (lock.acquire(), order.append("other"), lock.release()))
            other.start()
            other.join(5)
        self.assertEqual(order[-1], "other", "`unlocked` lets go of every level")
        lock.release()
        lock.release()
        self.assertTrue(lock.acquire(blocking=False))
        lock.release()


if __name__ == "__main__":
    unittest.main()
