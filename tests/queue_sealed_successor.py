#!/usr/bin/env python3
"""Sealed successor membership, background ownership and promotion against real Git chains."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from queue_controller import PROJECT, ControllerCase

from tauceti_queue import chain, feeds
from tauceti_queue.controller import DEFAULT_SETTINGS, LANE_CONTROL, VERDICT_CONTEXTS, TaskError
from tauceti_queue.fakes import Resolution, ScriptedAgent, make_controller, reopen_controller, run_git


class SealedSuccessor(ControllerCase):
    def setUp(self):
        super().setUp()
        # A small configurable boundary exercises the same comparisons as the production 100.
        self.controller.set_setting("sealed_successor_min_members", 3, "test")
        self.controller.set_setting("repair_concurrency", 2, "test")
        self.repo.advance_main({"Old/Seed.lean": "-- seed\n"})
        self.failing_head()

    def add(self, batch, numbers, changes=None):
        for number in numbers:
            self.approve(number, (changes or {}).get(number, {f"P{number}.lean": f"{number}\n"}))
            row = self.controller.input_for(PROJECT, number)
            with self.controller._lock:
                self.assertTrue(self.controller._probe(row, batch, self.clock()))
            batch = self.controller.store.row("batches", {"id": batch["id"]})
        return batch

    def first(self, numbers=(201, 202, 203), changes=None):
        return self.add(self.controller._open_batch(), numbers, changes)

    def later(self, numbers=(301, 302, 303, 304), changes=None):
        batch = self.controller._create_open_batch(self.repo.main_sha(), self.clock())
        return self.add(batch, numbers, changes)

    def row(self, batch):
        return self.controller.store.row("batches", {"id": batch["id"]})

    def claim_prepare(self):
        # The head is failing: its repair must retain the first claim slot.
        head_task = self.controller.claim_task("head-worker", "admin-worker")
        self.assertEqual(head_task.kind, "repair")
        task = self.controller.claim_task("background-worker", "admin-worker")
        self.assertEqual(task.kind, "prepare")
        return task

    def test_oldest_seals_at_threshold_even_with_a_larger_later_batch(self):
        self.assertEqual(DEFAULT_SETTINGS["sealed_successor_min_members"], 100)
        first, later = self.first(), self.later()
        self.controller.tick()
        self.assertEqual((self.row(first)["sealed"], self.row(later)["sealed"]), (1, 0))
        self.assertEqual(self.row(first)["state"], "open", "background protocol remains compatible")
        self.assertEqual(self.controller.status()["sealed_successor"]["id"], first["id"])
        self.assertEqual(self.controller.status()["counters"]["successors_sealed"], 1)
        self.controller.tick()
        self.assertEqual(self.row(later)["sealed"], 0, "only one successor")
        self.assertEqual(len(self.controller.store.rows("journal", {"kind": "successor-sealed"})), 1)

    def test_smaller_oldest_is_not_overtaken_by_larger_later_batch(self):
        first, later = self.first((201, 202)), self.later()
        self.controller.tick()
        self.assertEqual((self.row(first)["sealed"], self.row(later)["sealed"]), (0, 0))
        self.assertIsNone(self.controller.status()["sealed_successor"])
        self.add(first, (203,))
        self.controller.tick()
        self.assertEqual(self.row(first)["sealed"], 1)

    def test_no_head_seals_immediately_below_the_threshold(self):
        self.controller.store.update("batches", {"state": "head"}, state="removed")
        first = self.first((201,))
        self.controller.tick()
        self.assertEqual(self.controller._head()["id"], first["id"])

    def test_sealed_successor_prepares_without_size_or_quiet_delay(self):
        first = self.first()
        self.controller.tick()
        status = self.controller.status()["sealed_successor"]
        self.assertEqual(status["quiet_seconds"], 0)
        self.assertLess(status["size"], self.controller.setting("prepare_min_members"))
        self.assertEqual(status["prepare_task"]["kind"], "prepare")
        task = self.claim_prepare()
        self.assertEqual((task.batch_id, task.base), (first["id"], first["base"]))
        self.assertIsNone(self.controller.claim_task("third-worker", "admin-worker"))
        self.assertEqual(len(self.github.runs), 1, "no background staging CI")

    def test_inflow_routes_away_before_claim_and_after_clean_preparation(self):
        first = self.first()
        self.controller.tick()
        self.approve(301, {"P301.lean": "301\n"})
        self.controller.tick()
        self.assertNotEqual(self.controller.input_for(PROJECT, 301)["batch_id"], first["id"])
        task = self.claim_prepare()
        self.controller.release_task(task.task_id, task.claim_token, "prepared_clean")
        self.approve(302, {"P302.lean": "302\n"})
        self.controller.tick()
        self.assertEqual(self.row(first)["version"], first["version"])
        self.assertEqual(self.row(first)["prepared_version"], first["version"])
        self.assertEqual(self.row(first)["sealed"], 1)
        self.assertNotEqual(self.controller.input_for(PROJECT, 302)["batch_id"], first["id"])

    def test_successor_does_not_consume_unsealed_capacity(self):
        self.controller.set_setting("open_batch_limit", 1, "test")
        first = self.first()
        self.controller.tick()
        self.approve(301, {"P301.lean": "301\n"})
        self.controller.tick()
        self.assertEqual(len(self.controller._unsealed_batches()), 1)
        self.assertEqual(len(self.controller._open_batches()), 2)
        self.assertNotEqual(self.controller.input_for(PROJECT, 301)["batch_id"], first["id"])

    def test_claimed_preparation_survives_freezing_and_adopts_edits(self):
        first = self.first()
        self.controller.set_setting("sealed_successor_min_members", 0, "test")
        self.controller.set_setting("prepare_min_members", 1, "test")
        self.controller.set_setting("prepare_quiet_seconds", 0, "test")
        self.controller.tick()
        agent = ScriptedAgent(
            "background-worker",
            "admin-worker",
            self.repo,
            self.root / "agent",
            lambda _: {f"{PROJECT}#202": Resolution({"P202.lean": "fixed\n"}, explanation="Fix P202.")},
        )
        self.controller.claim_task("head-worker", "admin-worker")
        task = agent.claim(self.controller)
        tip = agent.produce(task)
        self.controller.set_setting("sealed_successor_min_members", 3, "test")
        self.controller.tick()
        self.assertEqual(self.row(first)["sealed"], 1)
        self.controller.renew_task(task.task_id, task.claim_token)
        result = self.controller.submit_task(task.task_id, task.claim_token, tip)
        self.assertTrue(result.accepted, result)
        self.assertEqual(self.row(first)["sealed"], 1)
        self.assertEqual(self.repo.file_at(self.row(first)["tip"], "P202.lean"), "fixed\n")
        self.approve(301, {"P301.lean": "301\n"})
        self.controller.tick()
        self.assertEqual(self.row(first)["version"], result.version)

    def test_head_landing_waits_for_owner_then_promotes_and_replenishes(self):
        first, later = self.first(), self.later()
        self.controller.tick()
        task = self.claim_prepare()
        sealed_at = self.row(first)["sealed_at"]
        # An external landing is reconciled while the successor is being prepared.
        run_git(
            self.repo.clone, "push", "-q", str(self.repo.origin), f"{self.controller._head()['tip']}:refs/heads/main"
        )
        self.clock.advance(1)
        self.controller.tick()
        self.assertIsNone(self.controller._head())
        self.assertEqual(self.row(first)["state"], "open")
        self.controller.renew_task(task.task_id, task.claim_token)
        self.controller.release_task(task.task_id, task.claim_token, "prepared_clean")
        self.controller.tick()
        self.assertEqual(self.controller._head()["id"], first["id"])
        self.assertEqual(self.controller._head()["sealed_at"], sealed_at)
        self.assertEqual(self.row(later)["sealed"], 1, "replenish the successor immediately")
        self.assertEqual(len(self.github.runs), 2, "the new head gets authoritative CI")
        self.assertEqual(self.github.runs[-1].head_sha, self.controller._head()["tip"])

    def test_headless_handoff_fills_two_seals_without_interrupting_the_preparation_owner(self):
        first, later = self.first(), self.later()
        third = self.later((401, 402, 403, 404, 405))
        self.controller.tick()
        task = self.claim_prepare()
        run_git(
            self.repo.clone, "push", "-q", str(self.repo.origin), f"{self.controller._head()['tip']}:refs/heads/main"
        )
        self.controller.tick()
        self.assertIsNone(self.controller._head())
        self.assertEqual([self.row(b)["sealed"] for b in (first, later, third)], [1, 1, 0])
        members = sorted(m["source_pr"] for m in self.controller.members(later["id"]))
        # R2 (decision 153): in the handoff window the batch behind the next head is neither rebased onto
        # `main` nor prepared there; it is pre-rebased onto that head's tip once it is dispatched.
        self.assertEqual(self.row(later)["base"], later["base"], "not rebased onto main in the handoff window")
        self.assertNotEqual(later["base"], self.repo.main_sha())
        self.assertIsNone(self.controller._open_own_base_prepare(self.row(later)))
        self.assertEqual(self.controller.store.row("tasks", {"id": task.task_id})["state"], "open")
        self.controller.renew_task(task.task_id, task.claim_token)
        active = self.controller._active_claims(first["id"], task_id=task.task_id)
        self.assertEqual(len(active), 1)
        self.approve(501, {"P501.lean": "501\n"})
        self.controller.tick()
        self.assertEqual(sorted(m["source_pr"] for m in self.controller.members(later["id"])), members)
        self.assertNotIn(self.controller.input_for(PROJECT, 501)["batch_id"], (first["id"], later["id"]))
        sealed_at = self.row(later)["sealed_at"]
        self.controller.release_task(task.task_id, task.claim_token, "prepared_clean")
        self.controller.tick()
        self.assertEqual(self.controller._head()["id"], first["id"])
        self.assertEqual(self.row(later)["sealed_at"], sealed_at)
        self.assertEqual([self.row(b)["sealed"] for b in (first, later, third)], [1, 1, 0])

    def test_headless_claimed_unsealed_batch_and_its_successor_both_freeze(self):
        first, later = self.first(), self.later()
        self.controller.set_setting("sealed_successor_min_members", 0, "test")
        self.controller.set_setting("prepare_min_members", 1, "test")
        self.controller.set_setting("prepare_quiet_seconds", 0, "test")
        self.controller.tick()
        task = self.claim_prepare()
        self.controller.store.update("batches", {"state": "head"}, state="removed")
        self.controller.set_setting("sealed_successor_min_members", 3, "test")
        self.controller.tick()
        self.assertIsNone(self.controller._head())
        self.assertEqual((self.row(first)["sealed"], self.row(later)["sealed"]), (1, 1))
        self.controller.renew_task(task.task_id, task.claim_token)

    def headless(self, late=True, ahead_changes=None):
        """The head landed while the next batch is being prepared; returns it, the one behind, the task."""
        self.controller.set_setting("late_successor_insertion_enabled", late, "test")
        first, later = self.first(changes=ahead_changes), self.later()
        self.controller.tick()
        task = self.claim_prepare()
        run_git(
            self.repo.clone, "push", "-q", str(self.repo.origin), f"{self.controller._head()['tip']}:refs/heads/main"
        )
        self.controller.tick()
        self.assertIsNone(self.controller._head())
        self.controller.renew_task(task.task_id, task.claim_token)
        return first, later, task

    def batch_of(self, number):
        return self.controller.input_for(PROJECT, number)["batch_id"]

    def test_late_insertion_is_off_by_default(self):
        self.assertIs(DEFAULT_SETTINGS["late_successor_insertion_enabled"], False)
        first, later, _ = self.headless(late=False)
        self.assertEqual((self.row(first)["sealed"], self.row(later)["sealed"]), (1, 1))

    def test_late_pr_joins_the_batch_behind_until_the_next_batch_is_the_head(self):
        first, later, task = self.headless()
        self.assertEqual((self.row(first)["sealed"], self.row(later)["sealed"]), (1, 0))
        self.approve(501, {"P501.lean": "501\n"}, start=later["base"])
        self.controller.tick()
        self.assertEqual(self.batch_of(501), later["id"])
        self.assertEqual(self.controller.status()["counters"]["late_insertions"], 1)
        self.controller.release_task(task.task_id, task.claim_token, "prepared_clean")
        self.controller.tick()
        self.assertEqual(self.controller._head()["id"], first["id"])
        self.assertEqual(self.row(later)["sealed"], 1, "sealed once its preparation can start")
        self.approve(502, {"P502.lean": "502\n"}, start=later["base"])
        self.controller.tick()
        self.assertNotIn(self.batch_of(502), (first["id"], later["id"]))

    def test_late_pr_sharing_a_file_with_the_batch_ahead_goes_to_the_following_batch(self):
        first, later, _ = self.headless()
        self.approve(501, {"P201.lean": "other\n"}, start=later["base"])
        self.controller.tick()
        self.assertNotIn(self.batch_of(501), (first["id"], later["id"]))
        entries = self.controller.store.rows("journal", {"kind": "probe-late-overlap"})
        self.assertEqual([entry["batch_id"] for entry in entries], [later["id"]])
        self.assertIn('"paths":["P201.lean"]', entries[0]["detail"])
        self.assertEqual(self.controller.status()["counters"]["late_insertions_refused"], 1)
        self.approve(502, {"P502.lean": "502\n"}, start=later["base"])
        self.controller.tick()
        self.assertEqual(self.batch_of(502), later["id"], "a refusal does not close the batch")

    def test_emergency_head_keeps_the_overlap_check_active(self):
        first, later, _ = self.headless()
        self.controller.set_setting("emergency_enabled", True, "test")
        self.approve(600, {"Emergency.lean": "600\n"})
        request = self.controller.request_emergency(PROJECT, 600, "admin-worker", surface="test")
        self.assertTrue(request["accepted"])
        self.controller.tick()
        self.assertEqual(self.controller._head()["id"], self.batch_of(600))
        self.assert_late_overlap_refused(first, later)

    def test_control_lane_head_keeps_the_overlap_check_active(self):
        first, later, _ = self.headless()
        lane = self.controller._create_open_batch(self.repo.main_sha(), self.clock())
        lane = self.add(lane, (600,))
        self.controller.store.update("batches", {"id": lane["id"]}, lane=LANE_CONTROL)
        self.controller._make_head(self.row(lane), self.clock())
        self.assert_late_overlap_refused(first, later)

    def assert_late_overlap_refused(self, first, later):
        self.assertFalse(self.row(later)["sealed"])
        self.approve(501, {"P201.lean": "overlap\n"}, start=later["base"])
        self.controller.tick()
        self.assertNotIn(self.batch_of(501), (None, first["id"], later["id"]))
        entries = self.controller.store.journal_entries("probe-late-overlap")
        self.assertEqual([entry["batch_id"] for entry in entries], [later["id"]])

    def assert_directory_rename_refused(self, ahead_changes, late_changes):
        first, later, _ = self.headless(ahead_changes={201: ahead_changes})
        self.assertTrue(set(ahead_changes).isdisjoint(late_changes))
        self.approve(501, late_changes, start=later["base"])
        self.controller.tick()
        self.assertNotIn(self.batch_of(501), (None, first["id"], later["id"]))
        entries = self.controller.store.journal_entries("probe-late-replay-conflict")
        self.assertEqual([entry["batch_id"] for entry in entries], [later["id"]])

    def test_late_addition_to_a_directory_renamed_by_the_batch_ahead_is_refused(self):
        self.assert_directory_rename_refused(
            {"Old/Seed.lean": None, "New/Seed.lean": "-- seed\n"}, {"Old/Late.lean": "-- late\n"}
        )

    def test_late_rename_of_a_directory_with_an_addition_in_the_batch_ahead_is_refused(self):
        self.assert_directory_rename_refused(
            {"Old/Extra.lean": "-- extra\n"}, {"Old/Seed.lean": None, "New/Seed.lean": "-- seed\n"}
        )

    def test_no_hold_without_pre_rebase(self):
        self.controller.set_setting("pre_rebase_enabled", False, "test")
        first, later, _ = self.headless()
        self.assertEqual((self.row(first)["sealed"], self.row(later)["sealed"]), (1, 1))

    def pre_rebased_handoff(self):
        self.controller, self.github, self.repo, self.clock = make_controller(self.root / "verified")
        self.addCleanup(self.controller.store.close)
        self.github.admins.add("admin-worker")
        for key, value in {
            "sealed_successor_min_members": 3,
            "late_successor_insertion_enabled": True,
            "repair_concurrency": 3,
            "background_start_limit": 3,
        }.items():
            self.controller.set_setting(key, value, "test")
        self.approve(101, {"A.lean": "a\n"})
        self.controller.tick()
        head = self.controller._head()
        self.controller.store.update("batches", {"id": head["id"]}, verified_tip=head["tip"])
        first = self.first()
        later = self.later(changes={301: {"P201.lean": "301's version\n"}})
        self.controller.tick()
        first = self.row(first)
        self.assertTrue(first["pre_rebase_tip"])
        return head, first, later

    def land_during_preparation(self, head, first, later):
        run_git(self.repo.clone, "push", "-q", str(self.repo.origin), f"{head['tip']}:refs/heads/main")
        self.controller.tick()
        self.assertIsNone(self.controller._head())
        self.assertEqual(self.controller._successor_held_open(self.row(later)), (first["id"], first["pre_rebase_tip"]))

    def test_late_prs_are_carried_onto_the_claimed_pre_rebase_resolution(self):
        head, first, later = self.pre_rebased_handoff()
        preparing = self.controller.claim_task("preparer", "admin-worker")
        self.assertEqual((preparing.kind, preparing.batch_id), ("prepare", first["id"]))
        resolver = ScriptedAgent(
            "resolver",
            "admin-worker",
            self.repo,
            self.root / "resolver",
            lambda _: {f"{PROJECT}#301": Resolution({"P201.lean": "both versions\n"}, explanation="Kept both.")},
        )
        resolving = resolver.claim(self.controller)
        self.assertEqual(
            (resolving.kind, resolving.batch_id, resolving.onto), ("pre_rebase", later["id"], first["pre_rebase_tip"])
        )
        self.land_during_preparation(head, first, later)
        for number in (501, 502):
            self.approve(number, {f"P{number}.lean": f"{number}\n"}, start=later["base"])
            self.controller.tick()
            self.assertEqual(self.batch_of(number), later["id"])
        tip = resolver.produce(resolving)
        self.assertTrue(self.controller.submit_task(resolving.task_id, resolving.claim_token, tip).accepted)
        self.controller.release_task(preparing.task_id, preparing.claim_token, "prepared_clean")
        self.controller.tick()
        self.assertEqual(self.controller._head()["id"], first["id"])
        later = self.row(later)
        self.assertTrue(later["sealed"])
        for path, content in {"P201.lean": "both versions\n", "P501.lean": "501\n", "P502.lean": "502\n"}.items():
            self.assertEqual(chain.git(self.controller.clone, "show", f"{later['pre_rebase_tip']}:{path}"), content)
        tasks = self.controller.store.rows("tasks", {"batch_id": later["id"], "kind": "pre_rebase"})
        self.assertEqual([task["id"] for task in tasks], [resolving.task_id])

    def test_late_probe_is_retried_when_the_batch_ahead_moves_meanwhile(self):
        head, first, later = self.pre_rebased_handoff()
        preparer = ScriptedAgent(
            "preparer",
            "admin-worker",
            self.repo,
            self.root / "preparer",
            lambda _: {f"{PROJECT}#201": Resolution({"P501.lean": "ahead\n"}, explanation="Added a file.")},
            verified=True,
        )
        preparing = preparer.claim(self.controller)
        self.assertEqual((preparing.kind, preparing.batch_id), ("prepare", first["id"]))
        self.land_during_preparation(head, first, later)
        tip = preparer.produce(preparing)
        self.approve(501, {"P501.lean": "501\n"}, start=later["base"])
        row = self.controller.input_for(PROJECT, 501)
        original = self.controller._paths_shared_with_ahead

        def overlap_then_adopt(*args):
            paths = original(*args)
            self.assertFalse(paths)
            adoption = self.controller.submit_task(
                preparing.task_id, preparing.claim_token, tip, worker_notes=preparer.notes(tip)
            )
            self.assertTrue(adoption.accepted)
            return paths

        with self.controller._lock, patch.object(self.controller, "_paths_shared_with_ahead", overlap_then_adopt):
            self.assertFalse(self.controller._probe(row, self.row(later), self.clock()))
        self.assertNotEqual(first["pre_rebase_tip"], self.row(first)["pre_rebase_tip"])
        row = self.controller.input_for(PROJECT, 501)
        self.assertEqual(row["last_probe"], "batch-moved")
        with self.controller._lock:
            self.assertFalse(self.controller._probe(row, self.row(later), self.clock()))
        self.assertEqual(self.controller.input_for(PROJECT, 501)["last_probe"], "late-overlap")

    def test_late_pr_on_newer_main_goes_to_the_following_batch(self):
        first, later, _ = self.headless()
        self.assertNotEqual(later["base"], self.repo.main_sha())
        self.approve(501, {"P501.lean": "501\n"}, start=self.repo.main_sha())
        self.controller.tick()
        self.assertNotIn(self.batch_of(501), (None, first["id"], later["id"]))
        entries = self.controller.store.rows("journal", {"kind": "probe-late-newer-base"})
        self.assertEqual([entry["batch_id"] for entry in entries], [later["id"]])
        self.assertEqual(self.controller.status()["counters"]["late_insertions_refused"], 1)

    def test_handoff_does_not_skip_a_small_oldest_unsealed_batch(self):
        first = self.first()
        small = self.later((301, 302))
        bigger = self.later((401, 402, 403, 404))
        self.controller.tick()
        task = self.claim_prepare()
        run_git(
            self.repo.clone, "push", "-q", str(self.repo.origin), f"{self.controller._head()['tip']}:refs/heads/main"
        )
        self.controller.tick()
        self.assertIsNone(self.controller._head())
        self.assertEqual([self.row(b)["sealed"] for b in (first, small, bigger)], [1, 0, 0])
        self.controller.renew_task(task.task_id, task.claim_token)

    def test_preexisting_headless_state_is_repaired_on_the_next_tick_and_survives_restart(self):
        first, later = self.first(), self.later()
        self.controller.tick()
        task = self.claim_prepare()
        self.controller.store.update("batches", {"state": "head"}, state="removed")
        # Recover exactly the production state: one sealed preparation claim and no head.
        self.controller = reopen_controller(self.root, self.github, self.repo, self.clock)
        self.addCleanup(self.controller.store.close)
        self.controller.recover()
        self.controller.tick()
        self.assertEqual((self.row(first)["sealed"], self.row(later)["sealed"]), (1, 1))
        self.controller.renew_task(task.task_id, task.claim_token)
        self.controller.tick()
        self.assertEqual(len(self.controller.store.rows("journal", {"kind": "successor-sealed"})), 2)

    def test_unclaimed_offer_does_not_delay_promotion(self):
        first = self.first()
        self.controller.tick()
        taskid = self.controller.status()["sealed_successor"]["prepare_task"]["task_id"]
        run_git(
            self.repo.clone, "push", "-q", str(self.repo.origin), f"{self.controller._head()['tip']}:refs/heads/main"
        )
        self.controller.tick()
        self.assertEqual(self.controller._head()["id"], first["id"])
        self.assertEqual(self.controller.store.row("tasks", {"id": taskid})["resolution"], "sealed")

    def test_expired_owner_does_not_strand_successor(self):
        first = self.first()
        self.controller.tick()
        task = self.claim_prepare()
        run_git(
            self.repo.clone, "push", "-q", str(self.repo.origin), f"{self.controller._head()['tip']}:refs/heads/main"
        )
        self.clock.advance(self.controller.setting("claim_ttl_seconds") + 1)
        self.controller.tick()
        self.assertEqual(self.controller._head()["id"], first["id"])
        with self.assertRaises(TaskError):
            self.controller.renew_task(task.task_id, task.claim_token)

    def test_restart_keeps_sealing_claim_and_routing(self):
        first = self.first()
        self.controller.tick()
        task = self.claim_prepare()
        old = self.controller
        self.controller = reopen_controller(self.root, self.github, self.repo, self.clock)
        self.addCleanup(self.controller.store.close)
        self.controller.recover()
        self.assertTrue(self.controller.status()["sealed_successor"]["sealed"])
        self.controller.renew_task(task.task_id, task.claim_token)
        self.approve(301, {"P301.lean": "301\n"})
        self.controller.tick()
        self.assertEqual(self.row(first)["version"], first["version"])
        self.assertNotEqual(self.controller.input_for(PROJECT, 301)["batch_id"], first["id"])
        old.store.close()

    def test_disabling_successor_sealing_does_not_reopen_existing_successor(self):
        first = self.first()
        self.controller.tick()
        self.controller.set_setting("sealed_successor_min_members", 0, "test")
        self.approve(301, {"P301.lean": "301\n"})
        self.controller.tick()
        self.assertEqual(self.row(first)["sealed"], 1)
        self.assertNotEqual(self.controller.input_for(PROJECT, 301)["batch_id"], first["id"])

    def test_disabled_or_inference_hold_prevents_new_successor(self):
        first = self.first()
        self.controller.set_setting("sealed_successor_min_members", 0, "test")
        self.controller.tick()
        self.assertEqual(self.row(first)["sealed"], 0)
        self.controller.set_setting("sealed_successor_min_members", 3, "test")
        self.controller._set_state("inference_hold", {"since": self.clock(), "last_error": "test"})
        self.controller.tick()
        self.assertEqual(self.row(first)["sealed"], 0)

    def test_inflight_probe_cannot_append_after_membership_is_sealed(self):
        first = self.first()
        self.approve(301, {"P301.lean": "301\n"})
        row = self.controller.input_for(PROJECT, 301)
        original = chain.build

        def seal_during_probe(*args, **kwargs):
            self.controller.store.update("batches", {"id": first["id"]}, sealed=1, sealed_at=self.clock())
            return original(*args, **kwargs)

        with patch.object(chain, "build", seal_during_probe), self.controller._lock:
            self.assertFalse(self.controller._probe(row, first, self.clock()))
        self.assertEqual(self.row(first)["version"], first["version"])
        self.assertEqual(self.controller.input_for(PROJECT, 301)["state"], "waiting")

    def test_pre_rebased_preparation_is_reused_but_the_promoted_head_still_needs_ci(self):
        controller, github, repo, clock = make_controller(self.root / "pre-rebase")
        self.addCleanup(controller.store.close)
        github.admins.add("admin-worker")
        controller.set_setting("sealed_successor_min_members", 3, "test")
        controller.set_setting("repair_concurrency", 2, "test")
        for number in (101, 201, 202, 203):
            head = github.create_pr(number, {f"P{number}.lean": f"{number}\n"})
            controller.approve(PROJECT, number, head, "reviewer")
            if number == 101:
                controller.tick()
                # The head's tip passed its own verification: the successor may be prepared on it.
                running = controller._head()
                controller.store.update("batches", {"id": running["id"]}, verified_tip=running["tip"])
        controller.tick()
        successor = controller.status()["sealed_successor"]
        speculative = controller.claim_task("background-worker", "admin-worker")
        self.assertTrue(speculative.extra["pre_rebased"])
        controller.release_task(speculative.task_id, speculative.claim_token, "prepared_clean")
        prepared = controller.store.row("batches", {"id": successor["id"]})
        self.assertEqual(prepared["pre_rebase_prepared"], speculative.tip)
        self.assertEqual(len(github.runs), 1)
        github.complete_runs()
        for context in VERDICT_CONTEXTS:
            controller.handle_event("status", {"sha": github.runs[-1].head_sha, "context": context})
        controller.tick()  # land the preceding head
        controller.tick()  # promote and dispatch the successor
        head = controller._head()
        self.assertEqual((head["id"], head["tip"], head["base"]), (successor["id"], speculative.tip, repo.main_sha()))
        self.assertEqual(len(github.runs), 2)
        self.assertEqual(github.runs[-1].head_sha, speculative.tip)
        self.assertEqual(controller.status()["head"]["stage"], "ci")
        self.assertNotEqual(repo.main_sha(), speculative.tip)
        github.complete_runs()
        for context in VERDICT_CONTEXTS:
            controller.handle_event("status", {"sha": speculative.tip, "context": context})
        controller.tick()
        self.assertEqual(repo.main_sha(), speculative.tip)
        self.assertEqual(controller.store.row("batches", {"id": successor["id"]})["state"], "landed")

    def test_existing_public_feed_identifies_waiting_sealed_successor(self):
        first = self.first()
        self.controller.tick()
        feed = feeds.ControllerFeedSource(self.controller)
        batches = feed.active_batches(PROJECT, "main")
        successor = next(b for b in batches if b.id == first["id"])
        self.assertTrue(successor.sealed)
        self.assertEqual(successor.state, "waiting")
        self.assertEqual(successor.head_sha, first["tip"])


if __name__ == "__main__":
    import unittest

    unittest.main()
