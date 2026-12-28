#!/usr/bin/env python3
"""The automatic Mathlib bump (`tauceti_queue/bump_auto.py`): when it starts, what it lands, its time cap.

The controller approves the bump App's open `bump-mathlib/` PR and requests the emergency lane for
it inside a daily UTC window, at least a gap after the previous attempt, and withdraws it as
`gerat emergency-` and `gerat r-` would when it has not landed in time (docs/queue/operations.md,
"Automatic Mathlib bumps").
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from tauceti_queue import bump_auto  # noqa: E402
from tauceti_queue.admission import AdmissionPolicy, AdmissionPoller  # noqa: E402
from tauceti_queue.controller import VERDICT_CONTEXTS  # noqa: E402
from tauceti_queue.fakes import make_controller  # noqa: E402
from tauceti_queue.signers import Signers  # noqa: E402
from tauceti_queue.store import loads  # noqa: E402

PROJECT = "TauCetiProject/TauCeti"
BOT = "tauceti-review-bot[bot]"
BUMP = 500
TARGET = "e47bb54395afdff63598e17ec9949c29f2c26a0d"
HOUR = 3600


class BumpAutoCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.controller, self.github, self.repo, self.clock = make_controller(Path(self.tmp.name))
        self.addCleanup(self.controller.store.close)
        self.controller.set_setting("emergency_enabled", True, "t")
        self.to_hour(14, minutes=5)
        # The fake controller runs without policy admission; `Admission` below runs the real one.
        patcher = mock.patch.object(bump_auto, "policy_admission", return_value=True)
        self.admission_running = patcher.start()
        self.addCleanup(patcher.stop)

    def to_hour(self, hour, minutes=0):
        """Advance the clock to the next `hour`:`minutes` UTC."""
        now = self.clock()
        day = now - now % 86400
        target = day + hour * HOUR + minutes * 60
        if target <= now:
            target += 86400
        self.clock.advance(target - now)

    def bump(self, number=BUMP, files=None, *, author=BOT, ref=f"bump-mathlib/{TARGET}", labels=()):
        files = files or {"lake-manifest.json": '{"mathlib": "new"}\n', "TauCeti/Fix.lean": "-- adapted\n"}
        return self.github.create_pr(
            number, files, author=author, head_ref=ref, labels=labels, title="chore: bump Mathlib to e47bb543"
        )

    def enable(self):
        self.controller.set_setting("bump_auto_emergency", True, "t")

    def bump_status(self):
        return self.controller.status()["bump_auto"]

    def comments(self, kind):
        return [
            json.loads(row["payload"])["body"]
            for row in self.controller.store.rows("outbox", {"kind": "comment"})
            if row["key"].startswith(f"bump-auto:{kind}:")
        ]

    def evidence(self, number=BUMP):
        return loads(self.controller.input_for(PROJECT, number)["evidence"], {})

    def land(self):
        self.github.complete_runs()
        for context in VERDICT_CONTEXTS:
            self.controller.handle_event("status", {"sha": self.github.runs[-1].head_sha, "context": context})
        self.controller.tick()
        self.controller.tick()

    def fail_ci(self):
        self.github.ci_policy = lambda *_: (
            "fail",
            [{"kind": "compiler", "module": "TauCeti/Fix.lean", "message": "x"}],
        )


class Starting(BumpAutoCase):
    def test_off_by_default(self):
        self.assertFalse(self.controller.setting("bump_auto_emergency"))
        self.bump()
        self.controller.tick()
        self.assertIsNone(self.controller.input_for(PROJECT, BUMP))
        self.assertIn("off", self.bump_status()["waiting"]["reason"])
        self.assertNotIn("bot_pull_requests", [name for name, _ in self.github.calls])

    def test_starts_in_the_window_through_the_emergency_lane(self):
        head = self.bump()
        self.enable()
        self.controller.tick()
        row = self.controller.input_for(PROJECT, BUMP)
        self.assertEqual((row["state"], row["head_sha"]), ("inserted", head))
        evidence = self.evidence()
        self.assertEqual((evidence["kind"], evidence["actor_login"]), ("bump_auto", "controller:bump-auto"))
        self.assertEqual(evidence["emergency"]["surface"], "bump-auto")
        emergency = self.controller._emergency_batch()
        self.assertEqual(emergency["state"], "head")
        [started] = self.comments("started")
        self.assertTrue(started.startswith(":robot: The merge queue started an automatic Mathlib bump"))
        self.assertIn("not `lean-toolchain`", started)
        self.assertIn("inside the window 14:00 to 18:00 UTC", started)
        self.assertIn("`gerat emergency-` and `gerat r-`", started)
        self.assertEqual(len(self.controller.store.journal_entries("bump-auto-started")), 1)
        self.assertIsNotNone(
            self.controller.store.row("outbox", {"key": f"notify:bump-auto-started:{row['id']}"}), "Kim is told"
        )
        active = self.bump_status()["active"]
        self.assertEqual((active["number"], active["head"], active["requested"]), (BUMP, head, True))
        self.assertEqual(active["cap_at"] - active["started_at"], 4 * HOUR)
        self.controller.tick()
        self.assertEqual(len(self.comments("started")), 1, "once")

    def test_outside_the_window_nothing_starts(self):
        self.bump()
        self.enable()
        for hour in (13, 18, 2):
            self.to_hour(hour, 30)
            self.controller.tick()
            self.assertIsNone(self.controller.input_for(PROJECT, BUMP), hour)
        self.assertIn("outside the window", self.bump_status()["waiting"]["reason"])

    def test_the_window_may_wrap_past_midnight(self):
        self.assertTrue(bump_auto.window_open(22, 3, 23))
        self.assertTrue(bump_auto.window_open(22, 3, 2))
        self.assertFalse(bump_auto.window_open(22, 3, 3))
        self.assertFalse(bump_auto.window_open(5, 5, 5), "empty")
        self.assertFalse(bump_auto.window_open(14, 30, 15), "an hour past 23 opens nothing")

    def assert_not_started(self, why):
        self.controller.tick()
        self.assertIsNone(self.controller.input_for(PROJECT, BUMP))
        self.assertIn(why, self.bump_status()["waiting"]["reason"])

    def test_a_toolchain_bump_needs_its_own_switch(self):
        self.bump(files={"lake-manifest.json": "{}\n", "lean-toolchain": "v4.38.0\n", "TauCeti/Fix.lean": "-- x\n"})
        self.enable()
        self.assert_not_started("toolchain bumps are not automatic")
        self.controller.set_setting("bump_auto_toolchain", True, "t")
        self.clock.advance(bump_auto.CHECK_SECONDS)
        self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, BUMP)["state"], "inserted")
        self.assertTrue(self.bump_status()["active"]["toolchain"])

    def test_only_a_bump_of_the_bump_app_is_landed(self):
        cases = {
            "outside": dict(files={"lake-manifest.json": "{}\n", "scripts/x.py": "x\n"}),
            "no-manifest": dict(files={"TauCeti/Fix.lean": "-- x\n"}),
            "user": dict(author="alice"),
            "branch": dict(ref="feature/bump"),
            "held": dict(labels=("on-hold",)),
            "no-repair": dict(labels=("dont-repair-in-queue",)),
        }
        expected = {
            "outside": "outside TauCeti/",
            "no-manifest": "does not change lake-manifest.json",
            "user": "no open bump PR",
            "branch": "no open bump PR",
            "held": "carries on-hold",
            "no-repair": "carries dont-repair-in-queue",
        }
        self.enable()
        self.controller.set_setting("no_repair_labels", ["dont-repair-in-queue"], "t")
        for number, (case, kwargs) in enumerate(cases.items(), start=600):
            with self.subTest(case=case):
                self.bump(number, **kwargs)
                self.clock.advance(bump_auto.CHECK_SECONDS)
                self.controller.tick()
                self.assertIsNone(self.controller.input_for(PROJECT, number))
                self.assertIn(expected[case], self.bump_status()["waiting"]["reason"])
                self.github.prs[number]["state"] = "closed"

    def test_an_impostor_account_is_not_the_app(self):
        self.bump()
        self.github.prs[BUMP]["impostor"] = True
        self.enable()
        self.assert_not_started("not authored by the bump App")

    def test_a_conflicting_bump_or_two_open_bumps_wait(self):
        self.bump()
        self.github.prs[BUMP]["mergeable"] = "CONFLICTING"
        self.enable()
        self.assert_not_started("conflicts with main")
        self.github.prs[BUMP]["mergeable"] = "MERGEABLE"
        self.bump(BUMP + 1, ref="bump-mathlib/" + "f" * 40)
        self.clock.advance(bump_auto.CHECK_SECONDS)
        self.assert_not_started("more than one open bump PR")

    def test_another_emergency_or_a_stalled_queue_waits(self):
        self.bump()
        other = self.github.create_pr(101, {"A.lean": "a\n"})
        self.controller.approve(PROJECT, 101, other, "reviewer")
        self.assertTrue(self.controller.request_emergency(PROJECT, 101, "kim-em", surface="test")["accepted"])
        self.enable()
        self.assert_not_started("another emergency is active")
        self.controller.cancel_emergency(PROJECT, 101, "kim-em", surface="test")
        self.controller._set_state("head_progress", {"fingerprint": [1], "since": self.clock(), "alerted_at": 1})
        self.controller._set_state("bump_auto_checked_at", 0)
        with mock.patch.object(self.controller, "_head", return_value={"id": 7}):
            self.assertIn("no progress", bump_auto.blocker(self.controller, self.clock()))
        self.controller._set_state("inference_hold", {"since": self.clock(), "last_error": "429"})
        self.assertIn("inference hold", bump_auto.blocker(self.controller, self.clock()))

    def test_already_approved_by_a_person_is_left_alone(self):
        head = self.bump()
        self.controller.approve(PROJECT, BUMP, head, "kim-em")
        self.enable()
        self.controller.tick()
        self.assertEqual(self.evidence(), {}, "the person's approval, untouched")
        self.assertIsNone(self.bump_status()["active"])
        self.assertIn("already approved", self.bump_status()["waiting"]["reason"])

    def test_a_refused_emergency_request_takes_the_approval_back(self):
        self.bump()
        self.enable()
        with mock.patch.object(
            self.controller, "request_emergency", return_value={"accepted": False, "reason": "head-moved"}
        ):
            self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, BUMP)["state"], "cancelled")
        self.assertIsNone(self.bump_status()["active"])
        self.assertIsNone(self.bump_status()["last"], "never started: no gap and no block")
        self.assertFalse(self.controller.setting("bump_auto_blocked"))
        self.assertEqual(self.comments("started"), [])

    def test_a_start_cut_short_before_its_request_is_undone_and_started_afresh(self):
        self.bump()
        self.enable()
        with mock.patch.object(self.controller, "request_emergency", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, BUMP)["state"], "waiting")
        self.assertFalse(self.bump_status()["active"]["requested"])
        self.controller.tick()
        # Undone, not finished on the old reads: the next check reads the PR again.
        self.assertEqual(self.controller.input_for(PROJECT, BUMP)["state"], "cancelled")
        self.assertIsNone(self.bump_status()["active"])
        self.assertFalse(self.controller.setting("bump_auto_blocked"))
        self.assertEqual(self.comments("started"), [])
        self.clock.advance(bump_auto.CHECK_SECONDS + 1)
        self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, BUMP)["state"], "inserted")
        self.assertEqual(len(self.comments("started")), 1)

    def test_a_request_and_its_record_commit_together(self):
        # A crash right after the request leaves neither the request nor a record of it, so a restart
        # never finds a request the record does not know about.
        self.bump()
        self.enable()
        real = self.controller.request_emergency

        def request_then_crash(*args, **kwargs):
            real(*args, **kwargs)
            raise RuntimeError("crash")

        with mock.patch.object(self.controller, "request_emergency", side_effect=request_then_crash):
            with self.assertRaises(RuntimeError):
                self.controller.tick()
        row = self.controller.input_for(PROJECT, BUMP)
        self.assertFalse(self.controller._emergency_requested(row))
        self.assertFalse(self.bump_status()["active"]["requested"])
        self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, BUMP)["state"], "cancelled")
        self.assertIsNone(self.bump_status()["active"])
        self.assertFalse(self.controller.setting("bump_auto_blocked"))

    def test_a_start_whose_request_was_made_is_finished_after_a_restart(self):
        # A record written before this change could say `requested: false` with the request made.
        self.bump()
        self.enable()
        self.controller.tick()
        record = self.controller._state(bump_auto.ACTIVE)
        self.controller._set_state(bump_auto.ACTIVE, {**record, "requested": False})
        self.controller.tick()
        self.assertTrue(self.bump_status()["active"]["requested"])
        self.assertEqual(self.controller.input_for(PROJECT, BUMP)["state"], "inserted")
        self.assertFalse(self.controller.setting("bump_auto_blocked"))

    def test_a_hold_label_added_after_the_search_stops_the_start(self):
        self.bump()
        self.enable()
        real = self.github.fetch_pr

        def held(repo, number):
            pull = real(repo, number)
            return type(pull)(**{**vars(pull), "labels": (*pull.labels, "on-hold")})

        with mock.patch.object(self.github, "fetch_pr", side_effect=held):
            self.controller.tick()
        self.assertIsNone(self.controller.input_for(PROJECT, BUMP))
        self.assertIn("carries on-hold", self.bump_status()["waiting"]["reason"])

    def test_a_bump_whose_pins_main_already_has_is_not_landed(self):
        # The PR's own diff (from its merge base) still moves the pins, but main has since moved them too.
        self.bump()
        self.repo.advance_main({"lake-manifest.json": '{"mathlib": "new"}\n'}, "bump Mathlib by hand")
        self.enable()
        self.controller.tick()
        self.assertIsNone(self.controller.input_for(PROJECT, BUMP))
        self.assertIn("already matches", self.bump_status()["waiting"]["reason"])

    def test_a_bump_failing_the_diff_guards_is_not_landed(self):
        self.bump()
        self.enable()
        with mock.patch.object(bump_auto.diff_guard, "violations", return_value=("too many new files",)) as guard:
            self.controller.tick()
        self.assertNotIn("large_refactor", guard.call_args.kwargs, "staging's own guards, file caps included")
        self.assertIsNone(self.controller.input_for(PROJECT, BUMP))
        self.assertIn("too many new files", self.bump_status()["waiting"]["reason"])

    def test_nothing_starts_without_policy_admission(self):
        self.admission_running.return_value = False
        self.bump()
        self.enable()
        self.controller.tick()
        self.assertIsNone(self.controller.input_for(PROJECT, BUMP))
        self.assertIn("policy admission", self.bump_status()["waiting"]["reason"])

    def test_a_manual_approval_made_during_the_start_is_left_alone(self):
        head = self.bump()
        self.enable()
        real = self.controller.approve

        def manual_first(repo, number, sha, *args, **kwargs):
            real(repo, number, sha, "kim-em", 1, {"kind": "command", "actor_login": "kim-em", "head_sha": sha})
            return real(repo, number, sha, *args, **kwargs)

        with mock.patch.object(self.controller, "approve", side_effect=manual_first):
            self.controller.tick()
        row = self.controller.input_for(PROJECT, BUMP)
        self.assertIn(row["state"], ("waiting", "reserved", "inserted"))
        self.assertEqual(row["head_sha"], head)
        self.assertEqual(self.evidence()["kind"], "command", "the manual approval stands")
        self.assertNotIn("emergency", self.evidence(), "and is not sent to the emergency lane")
        self.assertIsNone(self.bump_status()["active"])
        self.assertIsNone(self.controller._emergency_batch())
        self.assertFalse(self.controller.setting("bump_auto_blocked"))


class Ending(BumpAutoCase):
    def start(self):
        self.bump()
        self.enable()
        self.controller.tick()
        self.batch = self.controller._emergency_batch()
        self.assertEqual(self.batch["state"], "head")
        self.controller.tick()
        self.assertIsNotNone(self.bump_status()["active"]["held_at"])

    def test_a_landed_bump_waits_the_gap_without_a_block(self):
        self.start()
        self.land()
        self.assertEqual(self.controller.input_for(PROJECT, BUMP)["state"], "landed")
        last = self.bump_status()["last"]
        self.assertEqual((last["outcome"], last["blocked"]), ("landed", False))
        self.assertIsNone(self.bump_status()["active"])
        self.assertFalse(self.controller.setting("bump_auto_blocked"))
        self.assertEqual(self.comments("landed"), [], "the queue's own landing comment says so")
        self.bump(BUMP + 1, {"lake-manifest.json": '{"mathlib": "newer"}\n'}, ref="bump-mathlib/" + "a" * 40)
        self.clock.advance(86400)
        self.to_hour(15)  # 25 hours later: inside the window, within the 40-hour gap
        self.controller.tick()
        self.assertIsNone(self.controller.input_for(PROJECT, BUMP + 1))
        self.assertIn("previous automatic bump ended", self.bump_status()["waiting"]["reason"])
        self.to_hour(14, 30)  # about 47 hours after the landing
        self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, BUMP + 1)["state"], "inserted")

    def test_the_time_cap_withdraws_it_as_emergency_minus_and_r_minus_and_blocks(self):
        self.fail_ci()
        self.start()
        self.github.complete_runs()
        self.controller.handle_event("status", {"sha": self.github.runs[-1].head_sha, "context": "build"})
        self.controller.tick()
        self.assertEqual(self.controller._open_task(self.controller._head())["kind"], "repair")
        self.clock.advance(4 * HOUR - 120)
        reasons = self.controller.tick()
        self.assertTrue(any("withdrawn at" in r for r in reasons), reasons)
        self.assertEqual(self.controller.store.row("batches", {"id": self.batch["id"]})["state"], "head")
        self.clock.advance(120)
        self.controller.tick()
        self.assertEqual(self.controller.store.row("batches", {"id": self.batch["id"]})["state"], "removed")
        [ended] = self.controller.store.journal_entries("emergency-ended")
        self.assertEqual((ended["detail"]["cause"], ended["detail"]["actor"]), ("cancelled", "controller:bump-auto"))
        row = self.controller.input_for(PROJECT, BUMP)
        self.assertEqual((row["state"], row["reason"]), ("cancelled", "unapproved"))
        self.assertTrue(self.controller.setting("bump_auto_blocked"))
        [withdrawn] = self.comments("withdrawn")
        self.assertTrue(withdrawn.startswith(":robot: The merge queue withdrew this automatic Mathlib bump"))
        self.assertIn(f"refs/tauceti-queue/batches/{self.batch['id']}/", withdrawn)
        self.assertIn("bump_auto_blocked false", withdrawn)
        alerts = self.controller.status()["alerts"]
        self.assertTrue(any("bump-auto-withdrawn" in a for a in alerts), alerts)
        self.assertTrue(any("automatic Mathlib bumps are paused" in a for a in alerts), alerts)
        self.assertIsNotNone(self.controller.store.row("outbox", {"key": f"notify:bump-auto-withdrawn:{row['id']}"}))
        # Blocked: the next window, past the gap, starts nothing until an admin clears the flag.
        self.github.push_pr(BUMP, {"TauCeti/Fix.lean": "-- adapted again\n"})
        self.clock.advance(2 * 86400)
        self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, BUMP)["state"], "cancelled")
        self.assertIn("paused", self.bump_status()["waiting"]["reason"])
        self.controller.set_setting("bump_auto_blocked", False, "kim-em")
        self.github.ci_policy = lambda *_: ("pass", [])
        self.to_hour(14, 10)
        self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, BUMP)["state"], "inserted")

    def test_the_time_cap_leaves_a_landing_batch_alone(self):
        self.start()
        self.clock.advance(4 * HOUR)
        with mock.patch.object(bump_auto, "_landing", return_value=True):
            reasons = self.controller.tick()
        self.assertTrue(any("while landing" in r for r in reasons), reasons)
        self.assertEqual(self.controller.input_for(PROJECT, BUMP)["state"], "inserted")
        self.assertFalse(self.controller.setting("bump_auto_blocked"))

    def test_a_person_withdrawing_the_emergency_ends_it_with_a_block(self):
        self.start()
        self.controller.cancel_emergency(PROJECT, BUMP, "kim-em", surface="comment")
        self.assertEqual(self.controller.input_for(PROJECT, BUMP)["state"], "waiting", "the approval stands")
        self.controller.tick()
        row = self.controller.input_for(PROJECT, BUMP)
        self.assertEqual((row["state"], row["reason"]), ("cancelled", "unapproved"), "it never joins an ordinary batch")
        self.assertEqual(self.bump_status()["last"]["outcome"], "emergency-withdrawn")
        self.assertTrue(self.controller.setting("bump_auto_blocked"))
        [ended] = self.comments("emergency-withdrawn")
        self.assertTrue(ended.startswith(":robot: This automatic Mathlib bump ended without landing"))

    def test_refused_before_the_head_waits_the_gap_without_a_block(self):
        self.bump()
        self.enable()
        self.controller.tick()
        record = self.controller._state(bump_auto.ACTIVE)
        record["held_at"] = None
        self.controller._set_state(bump_auto.ACTIVE, record)
        with self.controller._lock:
            self.controller._end_emergency(self.controller._emergency_batch(), "test", self.clock())
            self.controller._withdraw(PROJECT, BUMP, "conflicts-with-main", "queue")
        self.controller.tick()
        last = self.bump_status()["last"]
        self.assertEqual((last["outcome"], last["blocked"]), ("ended", False))
        self.assertFalse(self.controller.setting("bump_auto_blocked"))

    def test_a_withdrawn_request_never_lets_the_bump_join_an_ordinary_batch(self):
        """The approval outlives its emergency request for at least one pass; the insertion passes must
        never draw it, even when withdrawing it is refused at first."""
        self.start()
        other = self.github.create_pr(102, {"B.lean": "b\n"})
        self.controller.approve(PROJECT, 102, other, "reviewer")
        self.controller.cancel_emergency(PROJECT, BUMP, "kim-em", surface="comment")
        row = self.controller.input_for(PROJECT, BUMP)
        self.assertEqual(row["state"], "waiting")
        self.assertTrue(bump_auto.automatic(row))
        self.assertNotIn(row["id"], [r["id"] for r in self.controller._waiting()])
        refused = {"withdrawn": False, "reason": "claimed"}
        with mock.patch.object(self.controller, "_withdraw", return_value=refused):
            reasons = self.controller.tick()
        self.assertTrue(any("withdrawal is pending" in r for r in reasons), reasons)
        self.assertEqual(self.controller.input_for(PROJECT, BUMP)["state"], "waiting", "not drawn into a batch")
        self.assertFalse(bump_auto.vouches(self.controller, row, row["head_sha"]), "admission stops keeping it")
        self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, BUMP)["state"], "cancelled")
        self.assertTrue(self.controller.setting("bump_auto_blocked"))

    def test_a_person_withdrawing_before_the_head_also_blocks(self):
        self.bump()
        self.enable()
        self.controller.tick()
        record = self.controller._state(bump_auto.ACTIVE)
        self.controller._set_state(bump_auto.ACTIVE, {**record, "held_at": None})
        with self.controller._lock:
            self.controller._end_emergency(self.controller._emergency_batch(), "test", self.clock())
            self.controller._withdraw(PROJECT, BUMP, "unapproved", "kim-em")
        self.controller.tick()
        self.assertTrue(self.bump_status()["last"]["blocked"])
        self.assertTrue(self.controller.setting("bump_auto_blocked"))

    def test_a_start_cut_short_is_undone_once_it_may_no_longer_start(self):
        self.bump()
        self.enable()
        with mock.patch.object(self.controller, "request_emergency", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.controller.tick()
        self.controller.set_setting("bump_auto_emergency", False, "kim-em")
        self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, BUMP)["state"], "cancelled")
        self.assertIsNone(self.bump_status()["active"])
        self.assertEqual(self.comments("started"), [])

    def test_a_withdrawal_finished_after_a_restart_leaves_a_newer_manual_approval_alone(self):
        self.fail_ci()
        self.start()
        record = self.controller._state(bump_auto.ACTIVE)
        # The withdrawal was recorded and the process died; meanwhile an admin ended the attempt and
        # approved the same head again by hand.
        self.controller._set_state(
            bump_auto.ACTIVE,
            {**record, "withdrawing": {"at": self.clock(), "cause": "time-cap", "batch_id": None, "kept": []}},
        )
        self.controller.cancel_emergency(PROJECT, BUMP, "kim-em", surface="test")
        self.controller._withdraw(PROJECT, BUMP, "unapproved", "kim-em", remove_member=True)
        head = record["head"]
        self.controller.approve(PROJECT, BUMP, head, "kim-em", 1, {"kind": "command", "actor_login": "kim-em"})
        manual = self.controller.input_for(PROJECT, BUMP)
        self.assertIn(manual["state"], ("waiting", "reserved", "inserted"))
        self.controller.tick()
        after = self.controller.input_for(PROJECT, BUMP)
        self.assertEqual(after["id"], manual["id"])
        self.assertIn(after["state"], ("waiting", "reserved", "inserted"), "the manual approval stands")
        self.assertIsNone(self.bump_status()["active"])
        self.assertEqual(self.bump_status()["last"]["outcome"], "withdrawn")

    def test_pins_landed_on_main_before_it_holds_the_head_end_it_without_a_block(self):
        self.bump()
        self.enable()
        with mock.patch.object(self.controller, "_pick_emergency", return_value=None):
            self.controller.tick()
        self.assertTrue(self.bump_status()["active"]["requested"])
        self.repo.advance_main({"lake-manifest.json": '{"mathlib": "new"}\n'}, "bump Mathlib by hand")
        self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, BUMP)["state"], "cancelled")
        last = self.bump_status()["last"]
        self.assertEqual((last["outcome"], last["blocked"]), ("pins-on-main", False))
        self.assertIsNone(self.controller._emergency_batch())

    def test_an_admin_r_plus_takes_the_attempt_over(self):
        self.fail_ci()
        self.start()
        row = self.controller.input_for(PROJECT, BUMP)
        self.controller.approve(
            PROJECT,
            BUMP,
            row["head_sha"],
            "kim-em",
            0,
            {"kind": "command", "admin": True, "actor_id": 7, "actor_login": "kim-em", "merge_base_sha": "b" * 40},
        )
        self.assertIn("admin_reapproval", self.evidence())
        self.controller.tick()
        self.assertIsNone(self.bump_status()["active"])
        last = self.bump_status()["last"]
        self.assertEqual((last["outcome"], last["blocked"]), ("taken-over", False))
        self.clock.advance(5 * HOUR)
        self.controller.tick()
        after = self.controller.input_for(PROJECT, BUMP)
        self.assertEqual(after["id"], row["id"])
        self.assertIn(after["state"], ("waiting", "reserved", "inserted"), "no time cap withdraws it")

    def test_an_external_merge_is_not_a_failure(self):
        self.fail_ci()
        self.start()
        row = self.controller.input_for(PROJECT, BUMP)
        self.controller.store.update("inputs", {"id": row["id"]}, state="cancelled", reason="merged-externally")
        self.controller.tick()
        last = self.bump_status()["last"]
        self.assertEqual((last["outcome"], last["blocked"]), ("landed-externally", False))
        self.assertFalse(self.controller.setting("bump_auto_blocked"))

    def test_an_open_emergency_batch_no_longer_vouched_for_never_takes_the_head(self):
        self.bump()
        self.enable()
        with mock.patch.object(self.controller, "_seal", return_value=None):
            self.controller.tick()  # the emergency batch is built and stays open
        batch = self.controller._emergency_batch()
        self.assertEqual(batch["state"], "open")
        self.assertIsNone(self.controller._seal_blocked(batch))
        row = self.controller.input_for(PROJECT, BUMP)
        self.assertTrue(bump_auto.refuse(self.controller, row, self.clock()))
        self.assertIn("no longer vouched for", self.controller._seal_blocked(batch)[0])
        self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, BUMP)["state"], "cancelled")
        self.assertIsNone(self.controller._emergency_batch())
        self.assertEqual(self.bump_status()["last"]["outcome"], "refused")

    def test_turning_it_off_keeps_the_time_cap(self):
        self.fail_ci()
        self.start()
        self.controller.set_setting("bump_auto_emergency", False, "kim-em")
        self.clock.advance(4 * HOUR)
        self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, BUMP)["state"], "cancelled")
        self.assertEqual(self.bump_status()["last"]["outcome"], "withdrawn")


class Admission(BumpAutoCase):
    """`AdmissionIntake._bump_auto_approval`: the automatic approval stands in for review and PR CI only
    while the automatic bump's own record names it, and only for a bump of the Lake pins."""

    def setUp(self):
        super().setUp()
        self.intake = AdmissionPoller(
            self.controller,
            self.github,
            PROJECT,
            AdmissionPolicy(rubrics=["correctness"], prefix="TauCeti/", allow_files=[], signers=Signers.unchecked()),
            clock=self.clock,
        )

    def started(self, number=BUMP, files=None):
        head = self.bump(number, files=files, ref=f"bump-mathlib/{number:040d}")
        self.github.bump_verdicts = {head: True}
        self.enable()
        self.controller._set_state(bump_auto.CHECKED, 0)
        self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, number)["state"], "waiting", "admission evaluates first")
        return head

    def test_the_automatic_approval_is_kept_without_a_scoreboard(self):
        head = self.started()
        self.intake.run_once()
        self.assertEqual(self.controller.input_for(PROJECT, BUMP)["state"], "waiting")
        self.assertTrue(self.intake.is_current(BUMP, head))
        decision = json.loads(self.intake.state.get(BUMP)["decision"])
        self.assertEqual(decision["reason"], "automatic Mathlib bump")
        self.assertEqual(decision["evidence"]["bump_auto_approval"]["head_sha"], head)
        self.assertIn(("bump_guard", (head,)), self.github.calls)
        self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, BUMP)["state"], "inserted")

    def test_the_waiver_stays_narrow(self):
        for number, case in enumerate(("no-record", "other-head", "bump-fails", "toolchain"), start=700):
            with self.subTest(case=case):
                files = None
                if case == "toolchain":
                    files = {"lake-manifest.json": "{}\n", "lean-toolchain": "v-next\n"}
                    self.controller.set_setting("bump_auto_toolchain", True, "t")
                head = self.started(number, files)
                if case == "no-record":
                    self.controller._set_state(bump_auto.ACTIVE, None)
                elif case == "other-head":
                    record = self.controller._state(bump_auto.ACTIVE)
                    self.controller._set_state(bump_auto.ACTIVE, {**record, "head": "f" * 40})
                elif case == "bump-fails":
                    self.github.bump_verdicts = {head: False}
                elif case == "toolchain":
                    self.controller.set_setting("bump_auto_toolchain", False, "t")
                self.intake.run_once()
                self.controller.tick()  # the attempt carries out a withdrawal admission recorded
                self.assertEqual(self.controller.input_for(PROJECT, number)["state"], "cancelled")
                # Clear the way for the next case: this one is over, without a gap or a block.
                self.controller._set_state(bump_auto.ACTIVE, None)
                self.controller._set_state(bump_auto.LAST, None)
                self.controller.set_setting("bump_auto_blocked", False, "t")
                self.github.prs[number]["state"] = "closed"

    def green_scoreboard(self, number, head):
        ts = datetime.fromtimestamp(self.clock(), UTC).isoformat()
        meta = {
            "head_sha": head,
            "merge_base_sha": self.github.pr_merge_base(PROJECT, number, head),
            "round": 1,
            "ts": ts,
            "mode": "commit",
            "states": {"correctness": "green"},
        }
        self.github.review_comments[number] = [
            {
                "id": 10,
                "created_at": ts,
                "updated_at": ts,
                "body": "<!--tauceti-scoreboard-->\n<!--tauceti-meta:v1 " + json.dumps(meta) + "-->",
            }
        ]

    def test_a_failed_waiver_withdraws_the_approval_even_with_a_green_scoreboard(self):
        # A green scoreboard makes the PR review-safe, and failed PR CI leaves `merge` false: without
        # its own withdrawal the automatic approval would stay waiting, current, and be staged.
        head = self.started()
        self.green_scoreboard(BUMP, head)
        self.github.bump_verdicts = {head: False}
        self.intake.run_once()
        self.assertTrue(self.bump_status()["active"]["withdrawing"], "recorded at once, so nothing stages it")
        self.controller.tick()
        self.assertEqual(self.controller.input_for(PROJECT, BUMP)["state"], "cancelled")
        self.assertEqual(self.bump_status()["last"]["outcome"], "refused")
        self.controller.tick()
        self.assertIsNone(self.controller._emergency_batch())
        self.assertIsNone(self.bump_status()["active"])

    def test_a_toolchain_bump_is_not_staged_once_toolchain_bumps_are_turned_off(self):
        self.controller.set_setting("bump_auto_toolchain", True, "t")
        head = self.started(files={"lake-manifest.json": "{}\n", "lean-toolchain": "v-next\n"})
        self.intake.run_once()
        self.assertTrue(self.intake.is_current(BUMP, head))
        self.controller.set_setting("bump_auto_toolchain", False, "t")
        self.controller.tick()
        self.assertIsNone(self.controller._emergency_batch(), "the cached evaluation does not stage it")
        self.assertEqual(self.controller.input_for(PROJECT, BUMP)["state"], "cancelled")
        last = self.bump_status()["last"]
        self.assertEqual((last["outcome"], last["blocked"]), ("toolchain-off", False))


if __name__ == "__main__":
    unittest.main()
