"""Primary intake with real controller/SQLite/git: safe decisions, fairness and crash recovery."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import json
import sys
import tempfile
import threading
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tauceti_queue import diff_guard, feeds, webhook
from tauceti_queue.admission import AdmissionPolicy, AdmissionPoller, policy
from tauceti_queue.fakes import make_controller, reopen_controller
from tauceti_queue.github_adapter import GitHubClient, RateLimited, RequestDeferred
from tauceti_queue.ports import GitHubUnavailable, Status
from tauceti_queue.signers import Signers

REPO = "TauCetiProject/TauCeti"


class AdmissionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.controller, self.github, self.repo, self.clock = make_controller(self.tmp.name)
        self.addCleanup(lambda: self.controller.store.close())
        self.config = AdmissionPolicy(
            rubrics=["correctness", "reuse"], prefix="TauCeti/", allow_files=[], signers=Signers.unchecked()
        )
        self.intake = AdmissionPoller(self.controller, self.github, REPO, self.config, clock=self.clock)

    def review(self, number=1, *, state="green", round=1, comment=10, rubrics=None):
        head = self.github.prs[number]["head_sha"]
        base = self.github.pr_merge_base(REPO, number, head)
        ts = datetime.fromtimestamp(self.clock(), UTC).isoformat()
        previous = self.github.review_comments.get(number, [{}])[0]
        meta = {
            "head_sha": head,
            "merge_base_sha": base,
            "round": round,
            "ts": ts,
            "mode": "commit",
            "states": {r: state for r in rubrics or self.config.rubrics},
        }
        self.github.review_comments[number] = [
            {
                "id": comment,
                "created_at": previous.get("created_at", ts) if previous.get("id") == comment else ts,
                "updated_at": ts,
                "body": "<!--tauceti-scoreboard-->\n<!--tauceti-meta:v1 " + json.dumps(meta) + "-->",
            }
        ]

    def ready(self, number=1):
        head = self.github.create_pr(number, {f"TauCeti/P{number}.lean": f"-- {number}\n"})
        self.review(number)
        for context in ("build", "scope"):
            self.github.statuses[(head, context)] = Status("success", "", "", self.clock(), None)
        return head

    def ready_statuses(self, head):
        for context in ("build", "scope"):
            self.github.statuses[(head, context)] = Status("success", "", "", self.clock(), None)

    def event(self, kind, payload, delivery=""):
        receiver = webhook.WebhookReceiver(self.controller, self.github, repositories=[REPO])
        return receiver.handle(webhook.Delivery(kind, delivery, {**payload, "repository": {"full_name": REPO}}))

    def restart(self):
        self.controller.store.close()
        self.controller = reopen_controller(self.tmp.name, self.github, self.repo, self.clock)
        self.intake = AdmissionPoller(self.controller, self.github, REPO, self.config, clock=self.clock)

    def phase_in(self, cutoff):
        """Stand in for the pinned policy's table: `quality-pass` is asked of PRs above `cutoff`."""

        def with_phased_rubrics(rubrics, repo, pr):
            return [*rubrics, "quality-pass"] if repo == REPO and int(pr) > cutoff else list(rubrics)

        patcher = mock.patch.object(policy, "with_phased_rubrics", with_phased_rubrics, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = AdmissionPolicy(
            rubrics=self.config.rubrics, prefix="TauCeti/", allow_files=[], repository=REPO, signers=Signers.unchecked()
        )
        self.intake = AdmissionPoller(self.controller, self.github, REPO, self.config, clock=self.clock)

    def test_a_rubric_being_phased_in_is_required_only_of_prs_above_its_cutoff(self):
        self.phase_in(1)
        self.ready(1)
        self.ready(2)
        self.assertEqual(self.intake.run_once()["approved"], 1)
        self.assertEqual([row["number"] for row in self.controller.inputs()], [1])
        phased = [*self.config.rubrics, "quality-pass"]
        self.review(2, state="blocking_request", round=2, comment=11, rubrics=phased)
        self.intake.invalidate(2)
        self.assertEqual(self.intake.run_once()["approved"], 0)
        self.review(2, round=3, comment=11, rubrics=phased)
        self.intake.invalidate(2)
        self.assertEqual(self.intake.run_once()["approved"], 1)
        self.assertEqual(sorted(row["number"] for row in self.controller.inputs()), [1, 2])

    def test_only_a_named_repository_with_a_pinned_table_takes_a_phased_rubric(self):
        base = self.config.rubrics
        unnamed = AdmissionPolicy(rubrics=base, prefix="TauCeti/", allow_files=[], signers=Signers.unchecked())
        with mock.patch.object(policy, "with_phased_rubrics", None, create=True):
            named = AdmissionPolicy(
                rubrics=base, prefix="TauCeti/", allow_files=[], repository=REPO, signers=Signers.unchecked()
            )
            self.assertEqual(named.rubrics_for(9), base, "a pin that predates the table")
        self.phase_in(1)
        self.assertEqual(self.config.rubrics_for(1), base)
        self.assertEqual(self.config.rubrics_for(2), (*base, "quality-pass"))
        self.assertEqual(unnamed.rubrics_for(2), base)
        # Naming the repository must not re-evaluate every open PR when this is deployed.
        self.assertEqual(unnamed.revision, self.config.revision)

    def test_the_pinned_table_is_read_once_the_pin_has_one(self):
        table = getattr(policy, "PHASED_RUBRICS", None)
        if table is None:
            self.skipTest("the pinned review policy predates the phase-in table")
        named = AdmissionPolicy(
            rubrics=self.config.rubrics, prefix="TauCeti/", allow_files=[], repository=REPO, signers=Signers.unchecked()
        )
        with mock.patch.dict(table, {"quality-pass": {REPO: 100}}):
            self.assertEqual(named.rubrics_for(100), self.config.rubrics)
            self.assertEqual(named.rubrics_for(101), (*self.config.rubrics, "quality-pass"))
        with mock.patch.dict(table, {"quality-pass": {REPO: None}}):
            self.assertEqual(named.rubrics_for(101), self.config.rubrics)

    def signed(self, *signers):
        self.config = AdmissionPolicy(
            rubrics=["correctness", "reuse"],
            prefix="TauCeti/",
            allow_files=[],
            signers=Signers(lambda: signers, label="test", clock=self.clock),
        )
        self.intake = AdmissionPoller(self.controller, self.github, REPO, self.config, clock=self.clock)

    def post_as(self, number, login, **review):
        self.review(number, **review)
        board = self.github.review_comments[number][0]
        board["user"] = {"login": login}
        return board

    def test_only_a_signer_board_admits(self):
        self.signed("Reviewer")
        self.ready()
        self.post_as(1, "outsider")
        self.assertEqual(self.intake.run_once()["approved"], 0)
        self.post_as(1, "reviewer")
        self.intake.invalidate(1)
        self.assertEqual(self.intake.run_once()["approved"], 1)

    def test_an_outsider_board_cannot_supersede_a_signer_one(self):
        self.signed("reviewer")
        self.ready()
        blocking = self.post_as(1, "reviewer", state="blocking_request", comment=10)
        green = self.post_as(1, "outsider", comment=11)
        self.github.review_comments[1] = [blocking, green]
        self.assertEqual(self.intake.run_once()["approved"], 0)
        self.assertIn("not all-green", json.loads(self.intake.state.get(1)["decision"])["reason"])

    def test_an_outsider_board_from_before_the_rule_began_still_admits(self):
        self.signed("reviewer", "since:1796083200")  # 2026-12-01T00:00:00Z
        self.ready()
        board = self.post_as(1, "outsider")
        board["updated_at"] = "2026-12-01T00:00:00Z"
        self.assertEqual(self.intake.run_once()["approved"], 0)
        board["updated_at"] = "2026-11-30T23:59:59Z"
        self.intake.invalidate(1)
        self.assertEqual(self.intake.run_once()["approved"], 1)

    def test_only_a_membership_change_re_evaluates_after_a_restart(self):
        self.signed("reviewer")
        self.ready()
        self.post_as(1, "reviewer")
        self.assertEqual(self.intake.run_once()["approved"], 1)
        self.clock.advance(1000)
        self.signed("Reviewer")  # a restart: a new listing of the same team
        self.assertEqual(self.intake.run_once()["evaluated"], 0)
        self.clock.advance(1000)
        self.signed("reviewer", "newcomer")
        self.assertEqual(self.intake.run_once()["evaluated"], 1)

    def test_an_unavailable_signer_listing_leaves_the_pr_pending(self):
        def down():
            raise RuntimeError("404")

        self.config = AdmissionPolicy(
            rubrics=["correctness", "reuse"],
            prefix="TauCeti/",
            allow_files=[],
            signers=Signers(down, label="test", clock=self.clock),
        )
        self.intake = AdmissionPoller(self.controller, self.github, REPO, self.config, clock=self.clock)
        self.ready()
        summary = self.intake.run_once()
        self.assertEqual(summary["approved"], 0)
        self.assertGreaterEqual(summary["deferred"], 1)
        self.assertEqual(self.controller.inputs(), [])

    def test_persistent_self_tested_enters_staging_without_any_ci_receipt(self):
        head = self.ready()
        del self.github.statuses[(head, "build")]
        del self.github.statuses[(head, "scope")]
        self.github.labels[1].add("self-tested")
        self.assertEqual(self.intake.run_once()["approved"], 1)
        self.controller.tick()
        self.assertEqual(self.controller.inputs()[0]["state"], "inserted")
        self.assertNotIn((head, "build"), self.github.statuses)
        self.assertNotIn((head, "self-tested/1"), self.github.statuses)

    def self_tested(self, files):
        head = self.github.create_pr(1, files)
        self.review(1)
        self.github.labels[1].add("self-tested")
        return head

    def test_self_tested_heads_must_pass_the_pr_level_diff_guards(self):
        long = "".join(f"theorem t{i} : {i} = {i} := rfl\n" for i in range(1251))
        head = self.self_tested({"TauCeti/Long.lean": long})
        self.assertEqual(self.intake.run_once()["approved"], 0)
        self.assertEqual(self.controller.inputs(), [])
        decision = json.loads(self.intake.state.get(1)["decision"])
        self.assertIn(
            f"TauCeti/Long.lean: new Lean files must be at most {diff_guard.ci_git.NEW_FILE_LINE_CAP} lines",
            decision["reason"],
        )
        comments = [json.loads(row["payload"]) for row in self.controller.store.rows("outbox", {"kind": "comment"})]
        self.assertEqual(len(comments), 1)
        self.assertIn("cannot join the merge queue", comments[0]["body"])
        self.assertIn(f"diff-guard:{head}", comments[0]["marker"])
        # Re-evaluating the same head does not repeat the explanation.
        self.intake.invalidate(1)
        self.intake.run_once()
        self.assertEqual(len(self.controller.store.rows("outbox", {"kind": "comment"})), 1)

    def test_self_tested_heads_within_the_diff_guards_are_admitted(self):
        self.self_tested({"TauCeti/Short.lean": "-- short\n" * 1000})
        self.assertEqual(self.intake.run_once()["approved"], 1)
        self.assertEqual(self.controller.store.rows("outbox", {"kind": "comment"}), [])

    def test_an_admin_large_refactor_label_lifts_the_size_caps_at_admission(self):
        import subprocess

        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)

            def git(*args):
                return subprocess.run(
                    ["git", "-C", temp, "-c", "user.name=t", "-c", "user.email=t@t", *args],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()

            git("init", "--quiet")
            (repo / "TauCeti").mkdir()
            (repo / "TauCeti/A.lean").write_text("-- a\n")
            git("add", "--all")
            git("commit", "--quiet", "-m", "base")
            base = git("rev-parse", "HEAD")
            for index in range(diff_guard.ci_git.REVIEW_FILE_CAP + 1):
                (repo / "TauCeti" / f"F{index}.lean").write_text(f"-- {index}\n")
            git("add", "--all")
            git("commit", "--quiet", "-m", "head")
            head = git("rev-parse", "HEAD")
            committed = int(git("show", "-s", "--format=%ct", head))
            labelled = datetime.fromtimestamp(committed + 60, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

            def read(path):
                if "/events?" in path:
                    return [
                        {
                            "id": 1,
                            "event": "labeled",
                            "label": {"name": "large-refactor"},
                            "actor": {"login": "admin", "id": 7},
                            "created_at": labelled,
                        }
                    ]
                return {"role_name": "admin", "user": {"id": 7}}

            self.assertIn("too large to review", diff_guard.violations(repo, base, head)[0])
            self.assertFalse(diff_guard.large_refactor(repo, head, read, REPO, 1, ("self-tested",)))
            exempt = diff_guard.large_refactor(repo, head, read, REPO, 1, ("self-tested", "large-refactor"))
            self.assertTrue(exempt)
            self.assertEqual(diff_guard.violations(repo, base, head, large_refactor=exempt), ())

    def test_diff_guards_reject_executable_lean_files(self):
        # Main's security audit refuses library files whose mode is not 100644, so the shared guard
        # admission, repair and staging run must stop an executable .lean file before it lands.
        import subprocess

        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)

            def git(*args):
                return subprocess.run(
                    ["git", "-C", temp, "-c", "user.name=t", "-c", "user.email=t@t", *args],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()

            git("init", "--quiet")
            (repo / "TauCeti").mkdir()
            (repo / "TauCeti/A.lean").write_text("-- a\n")
            git("add", "--all")
            git("commit", "--quiet", "-m", "base")
            base = git("rev-parse", "HEAD")
            (repo / "TauCeti/B.lean").write_text("-- b\n")
            git("add", "--all")
            # Set the bit in the index, which does not depend on the filesystem's core.fileMode.
            git("update-index", "--chmod=+x", "TauCeti/A.lean", "TauCeti/B.lean")
            git("commit", "--quiet", "-m", "executable")
            head = git("rev-parse", "HEAD")
            (violation,) = diff_guard.violations(repo, base, head)
            self.assertIn("TauCeti/A.lean is executable (mode 100755)", violation)
            self.assertIn("TauCeti/B.lean is executable (mode 100755)", violation)
            self.assertEqual(diff_guard.violations(repo, base, head, large_refactor=True), (violation,))
            git("update-index", "--chmod=-x", "TauCeti/A.lean", "TauCeti/B.lean")
            git("commit", "--quiet", "-m", "clear the executable bit")
            self.assertEqual(diff_guard.violations(repo, base, git("rev-parse", "HEAD")), ())

    def test_repair_reads_the_large_refactor_exemption_from_the_admitted_head(self):
        from tauceti_queue.controller import Controller

        member = {"accepted_head": "a" * 40}
        exempt = {"head_sha": "a" * 40, "evidence": json.dumps({"large_refactor": True})}
        self.assertTrue(Controller._large_refactor_member(member, exempt))
        self.assertFalse(Controller._large_refactor_member(member, {**exempt, "head_sha": "b" * 40}))
        self.assertFalse(Controller._large_refactor_member(member, {**exempt, "evidence": "{}"}))

    def test_a_label_change_after_approval_updates_only_the_exemption_evidence(self):
        from tauceti_queue.store import dumps

        current = {"id": 9, "head_sha": "a" * 40, "evidence": json.dumps({"kind": "admission_policy"})}
        with mock.patch.object(self.controller.store, "update") as update:
            self.intake._sync_large_refactor(current, "b" * 40, True)
            update.assert_not_called()
            self.intake._sync_large_refactor(current, "a" * 40, False)
            update.assert_not_called()
            self.intake._sync_large_refactor(current, "a" * 40, True)
        update.assert_called_once_with(
            "inputs", {"id": 9}, evidence=dumps({"kind": "admission_policy", "large_refactor": True})
        )
        labelled = {**current, "evidence": json.dumps({"kind": "admission_policy", "large_refactor": True})}
        with mock.patch.object(self.controller.store, "update") as update:
            self.intake._sync_large_refactor(labelled, "a" * 40, False)
        update.assert_called_once_with("inputs", {"id": 9}, evidence=dumps({"kind": "admission_policy"}))

    def test_ci_built_heads_rely_on_pr_ci_for_the_diff_guards(self):
        with mock.patch("tauceti_queue.diff_guard.violations") as measure:
            self.ready()
            self.assertEqual(self.intake.run_once()["approved"], 1)
        measure.assert_not_called()

    def test_any_authors_label_stands_in_for_ci_until_removed(self):
        head = self.ready()
        del self.github.statuses[(head, "build")]
        self.assertEqual(self.intake.run_once()["approved"], 0)
        self.github.labels[1].add("self-tested")
        self.event("pull_request", {"number": 1, "action": "labeled", "label": {"name": "self-tested"}})
        self.assertEqual(self.intake.run_once()["approved"], 1)
        generation = self.intake.state.get(1)["generation"]
        self.event("pull_request", {"number": 1, "action": "unlabeled", "label": {"name": "self-tested"}})
        self.assertEqual(self.intake.state.get(1)["generation"], generation + 1)

    def test_a_self_tested_rule_change_re_evaluates_only_evidence_refusals_once(self):
        for number, missing in ((1, "build"), (3, "scope")):
            head = self.ready(number)
            del self.github.statuses[(head, missing)]
            self.github.labels[number].add("self-tested")
        self.ready(2)
        unlabelled = self.ready(4)
        del self.github.statuses[(unlabelled, "build")]
        with mock.patch("tauceti_tools.self_tested.accepted", return_value=False):  # the old team rule
            self.assertEqual(self.intake.run_once()["approved"], 1)
        reasons = {n: json.loads(self.intake.state.get(n)["decision"])["reason"] for n in (1, 3, 4)}
        self.assertTrue(reasons[1].startswith("build is not green"), reasons)
        self.assertTrue(reasons[3].startswith("trusted CI scope status is not green"), reasons)
        # A database from before the current self-tested rules.
        self.controller.store.execute("DELETE FROM settings WHERE key LIKE 'state:self_tested_policy:%'")
        approved = self.intake.state.get(2)["generation"]
        self.restart()
        self.assertEqual(self.intake.state.get(2)["generation"], approved, "an admitted head is not re-read")
        self.assertEqual(self.intake.run_once()["approved"], 2)
        self.assertEqual({row["number"] for row in self.controller.inputs()}, {1, 2, 3})
        refused = self.intake.state.get(4)["generation"]
        self.restart()
        self.assertEqual(self.intake.state.get(4)["generation"], refused, "once per rule version")

    def test_primary_intake_uses_published_review_and_unchanged_inputs_cost_no_evaluation(self):
        self.ready()
        result = self.intake.run_once()
        self.assertEqual(result["approved"], 1)
        row = self.controller.inputs()[0]
        self.assertEqual(json.loads(row["evidence"])["kind"], "admission_policy")
        count = sum(call[0] == "admission_snapshot" for call in self.github.calls)
        self.clock.advance(1000)
        self.assertEqual(self.intake.run_once()["evaluated"], 0)
        self.assertEqual(sum(call[0] == "admission_snapshot" for call in self.github.calls), count)

    def test_build_change_without_pr_updated_at_creates_work(self):
        head = self.ready()
        self.github.statuses[(head, "build")] = Status("pending", "", "", self.clock(), None)
        self.assertEqual(self.intake.run_once()["approved"], 0)
        self.github.statuses[(head, "build")] = Status("success", "", "", self.clock(), None)
        self.event("status", {"sha": head, "context": "build"})
        self.assertEqual(self.intake.run_once()["approved"], 1)

    def test_queue_output_labels_and_title_edits_do_not_dirty_completed_work(self):
        head = self.ready()
        self.intake.run_once()
        completed = self.intake.state.get(1)
        snapshots = sum(call[0] == "admission_snapshot" for call in self.github.calls)
        for label in ("bors-staging", "repaired-in-queue", "unrelated-label"):
            for action in ("labeled", "unlabeled"):
                with self.subTest(label=label, action=action):
                    self.event(
                        "pull_request",
                        {
                            "number": 1,
                            "action": action,
                            "label": {"name": label},
                            "pull_request": {"head": {"sha": head}},
                        },
                    )
                    self.assertEqual(self.intake.state.get(1), completed)
        self.event(
            "pull_request",
            {"number": 1, "action": "edited", "changes": {"title": {"from": "Old title"}}},
        )
        self.assertEqual(self.intake.state.get(1), completed)
        self.assertEqual(self.intake.run_once()["evaluated"], 0)
        self.assertEqual(sum(call[0] == "admission_snapshot" for call in self.github.calls), snapshots)

    def test_policy_label_body_and_unknown_pr_events_still_dirty_work(self):
        self.ready()
        self.intake.run_once()
        events = [
            {"action": action, "label": {"name": label}}
            # `on-hold` stops an automatic Mathlib bump (`bump_auto.HOLD_LABELS`).
            for label in ("hold", "on-hold", "dont-repair-in-queue", "needs-rebase")
            for action in ("labeled", "unlabeled")
        ] + [
            {"action": "edited", "changes": {"body": {"from": "Old body"}}},
            {"action": "edited", "changes": {"title": {"from": "Old title"}, "base": {"ref": {"from": "main"}}}},
            {"action": "edited"},
            {"action": "labeled"},
            {"action": "synchronize"},
            {"action": "closed"},
            {"action": "converted_to_draft"},
            {"action": "unknown-action"},
        ]
        for event in events:
            with self.subTest(event=event):
                generation = self.intake.state.get(1)["generation"]
                self.event("pull_request", {"number": 1, **event})
                self.assertEqual(self.intake.state.get(1)["generation"], generation + 1)

    def test_custom_no_repair_labels_match_case_insensitively_in_events_and_versions(self):
        head = self.ready()
        self.intake.run_once()
        self.controller.set_setting("no_repair_labels", ["CUSTOM-NO-REPAIR"], "test")
        self.github.labels[1].add("custom-no-repair")
        generation = self.intake.state.get(1)["generation"]
        self.event("pull_request", {"number": 1, "action": "labeled", "label": {"name": "custom-no-repair"}})
        self.assertEqual(self.intake.state.get(1)["generation"], generation + 1)
        self.assertEqual(self.controller.input_for(REPO, 1)["no_repair"], 1)
        source = {"state": "open", "head": head}
        self.assertNotEqual(
            self.intake._version(source), self.intake._version(source | {"labels": ["custom-no-repair"]})
        )
        self.assertNotEqual(self.intake._version(source), self.intake._version(source | {"labels": ["on-hold"]}))

    def test_inference_outage_preserves_primary_intake_and_resumes_the_same_queue(self):
        for _ in range(self.controller.setting("inference_failure_threshold")):
            self.controller.report_inference("worker", False, "all providers unavailable")
        self.ready()
        self.assertEqual(self.intake.run_once()["approved"], 1)
        self.controller.tick()
        self.assertEqual(self.controller.inputs()[0]["state"], "inserted")
        self.assertEqual(self.github.dispatches, [])
        hold = self.controller.inference_hold()
        membership = self.controller.store.rows("members")
        self.restart()
        self.assertEqual(self.controller.inference_hold(), hold)
        self.assertEqual(self.controller.store.rows("members"), membership)
        self.controller.report_inference("worker", True)
        self.controller.tick()
        self.assertEqual(len(self.github.dispatches), 1)
        self.assertIsNone(self.controller.inference_hold())

    def test_unsafe_review_revokes_waiting_but_neutral_build_does_not(self):
        head = self.ready()
        self.intake.run_once()
        self.github.statuses[(head, "build")] = Status("failure", "", "", self.clock(), None)
        self.intake.invalidate(1)
        self.intake.run_once()
        self.assertEqual(self.controller.inputs()[0]["state"], "waiting")
        self.review(state="blocking_block", round=2)
        self.intake.invalidate(1)
        self.intake.run_once()
        self.assertEqual(self.controller.inputs()[0]["state"], "cancelled")
        self.assertEqual(self.controller.inputs()[0]["reason"], "review-unsafe")

    def withdrawn_comments(self):
        rows = self.controller.store.rows("outbox", {"kind": "comment"})
        return [json.loads(row["payload"]) for row in rows if "withdrawal:" in json.loads(row["payload"])["marker"]]

    def test_a_withdrawn_human_approval_is_explained_once_per_head_when_enabled(self):
        head = self.github.create_pr(1, {"TauCeti/P1.lean": "-- 1\n"})
        self.review(rubrics=["correctness"])  # a scoreboard without the `reuse` row
        self.ready_statuses(head)
        self.controller.set_setting("withdrawal_comment_enabled", True, "test")
        self.controller.approve(REPO, 1, head, "kim-em", evidence={"kind": "issue_comment"})
        self.intake.run_once()
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "cancelled")
        [comment] = self.withdrawn_comments()
        self.assertEqual(comment["marker"], f"<!-- tauceti-queue withdrawal:{head} -->")
        self.assertIn(f"withdrew the approval of `{head[:7]}`", comment["body"])
        self.assertIn(f"https://github.com/{REPO}/pull/1#issuecomment-10", comment["body"])
        self.assertIn("- Missing: `reuse`.", comment["body"])
        self.assertNotIn("Not green", comment["body"])
        # A second approval of the same head that is withdrawn again posts nothing new.
        self.controller.approve(REPO, 1, head, "kim-em", evidence={"kind": "issue_comment"})
        self.intake.run_once()
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "cancelled")
        self.assertEqual(len(self.withdrawn_comments()), 1)

    def test_a_withdrawal_names_the_rows_that_are_not_green(self):
        head = self.ready()
        self.review(state="blocking_request", rubrics=["correctness"])
        self.controller.set_setting("withdrawal_comment_enabled", True, "test")
        self.controller.approve(REPO, 1, head, "kim-em", evidence={"kind": "issue_comment"})
        self.intake.run_once()
        [comment] = self.withdrawn_comments()
        self.assertIn("- Not green: `correctness` (blocking_request).", comment["body"])
        self.assertIn("- Missing: `reuse`.", comment["body"])

    def test_withdrawals_stay_silent_by_default_and_for_machine_approvals(self):
        head = self.github.create_pr(1, {"TauCeti/P1.lean": "-- 1\n"})
        self.review(rubrics=["correctness"])
        self.ready_statuses(head)
        self.controller.approve(REPO, 1, head, "kim-em", evidence={"kind": "issue_comment"})
        self.intake.run_once()
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "cancelled")
        self.assertEqual(self.withdrawn_comments(), [])
        # Enabled, an approval a machine made is still withdrawn silently.
        self.controller.set_setting("withdrawal_comment_enabled", True, "test")
        self.controller.approve(REPO, 1, head, "eligibility", evidence={"kind": "eligibility_check"})
        self.intake.run_once()
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "cancelled")
        self.assertEqual(self.withdrawn_comments(), [])
        self.controller.set_setting("withdrawal_comment_enabled", True, "test")
        self.ready()
        self.intake.invalidate(1)
        self.intake.run_once()
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "waiting")
        self.review(state="blocking_block", round=2)
        self.intake.invalidate(1)
        self.intake.run_once()
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "cancelled")
        self.assertEqual(self.withdrawn_comments(), [])

    def test_cancel_survives_restart_ci_change_incidental_review_edit_and_late_legacy_check(self):
        head = self.ready()
        self.intake.run_once()
        self.controller.unapprove(REPO, 1, "kim-em")
        self.restart()
        self.clock.advance(1000)
        self.github.review_comments[1][0]["body"] += "\nAccounting corrected."
        self.github.review_comments[1][0]["updated_at"] = datetime.fromtimestamp(self.clock(), UTC).isoformat()
        check = self.github.publish_check(1)
        self.event("check_run", {"check_run": check})
        self.event("status", {"sha": head, "context": "build"})
        self.intake.run_once()
        self.assertEqual(len(self.controller.inputs()), 1)
        self.assertEqual(self.controller.inputs()[0]["state"], "cancelled")
        self.clock.advance(1)
        self.review(round=2)
        self.intake.invalidate(1)
        self.assertEqual(self.intake.run_once()["approved"], 1)

    def test_cancel_before_initial_evaluation_is_durable(self):
        head = self.ready()
        self.controller.cancel(REPO, 1, "kim-em", head_sha=head)
        self.restart()
        self.assertEqual(self.intake.run_once()["approved"], 0)
        self.assertEqual(self.controller.inputs(), [])
        self.clock.advance(1)
        self.review(round=2)
        self.intake.invalidate(1)
        self.assertEqual(self.intake.run_once()["approved"], 1)

    def test_rejection_is_consumed_while_close_is_pending_and_after_restart(self):
        self.ready()
        self.assertEqual(self.intake.run_once()["approved"], 1)
        self.controller.tick()
        row = self.controller.input_for(REPO, 1)
        self.clock.advance(1)
        rejected_at = self.clock()
        with self.controller.store.transaction():
            self.controller.store.update("inputs", {"id": row["id"]}, state="cancelled", reason="empty-commit")
            self.controller.store.journal(self.clock(), "landed", row["batch_id"], members=[], rejected=[1])
        self.clock.advance(10)
        self.intake.invalidate(1)
        self.assertEqual(self.intake.run_once()["approved"], 0)
        self.assertEqual(self.intake.state.get(1)["cancelled_at"], rejected_at)
        self.restart()
        self.intake.invalidate(1)
        self.assertEqual(self.intake.run_once()["approved"], 0)
        self.assertEqual(len(self.controller.inputs()), 1)
        self.assertEqual(self.github.prs[1]["state"], "open")
        self.clock.advance(1)
        self.review(round=2, comment=11)
        self.intake.invalidate(1)
        self.assertEqual(self.intake.run_once()["approved"], 1, "fresh review can authorize another attempt")

    def test_empty_landing_consumes_approval_before_the_close_or_next_evaluation(self):
        head = self.github.create_pr(1, {})
        self.review()
        for context in ("build", "scope"):
            self.github.statuses[(head, context)] = Status("success", "", "", self.clock(), None)
        self.assertTrue(self.controller.approve(REPO, 1, head, "reviewer")["accepted"])
        self.intake.run_once()
        self.controller.tick()
        self.github.start_runs()
        self.github.complete_runs()
        self.github.fail_next["close_pr"] = 1
        self.controller.tick()
        self.controller.tick()
        row = self.controller.input_for(REPO, 1)
        self.assertEqual(row["reason"], "empty-commit")
        self.assertEqual(self.github.prs[1]["state"], "open")
        self.assertEqual(self.intake.state.get(1)["cancelled_head_sha"], head)
        self.intake.invalidate(1)
        self.assertEqual(self.intake.run_once()["approved"], 0)
        self.assertEqual(len(self.controller.inputs()), 1)
        self.assertEqual(self.controller.input_for(REPO, 1)["reason"], "empty-commit")

    def test_cutover_uses_the_legacy_withdrawal_time_without_rejecting_a_new_comment(self):
        head = self.ready()
        self.controller.admission = None
        self.controller.approve(REPO, 1, head, "kim-em", 0, {"kind": "issue_comment"})
        self.clock.advance(1)
        self.controller.cancel(REPO, 1, "kim-em")
        self.clock.advance(60)
        self.review(round=2, comment=11)
        self.clock.advance(60)
        self.intake = AdmissionPoller(self.controller, self.github, REPO, self.config, clock=self.clock)
        self.assertEqual(self.intake.run_once()["approved"], 1)

    def test_cutover_does_not_treat_an_edit_of_the_cancelled_review_as_fresh_intent(self):
        head = self.ready()
        self.controller.admission = None
        self.controller.approve(REPO, 1, head, "kim-em", 0, {"kind": "issue_comment"})
        self.clock.advance(1)
        self.controller.cancel(REPO, 1, "kim-em")
        self.clock.advance(60)
        self.github.review_comments[1][0]["body"] += "\nAccounting updated."
        self.github.review_comments[1][0]["updated_at"] = datetime.fromtimestamp(self.clock(), UTC).isoformat()
        self.intake = AdmissionPoller(self.controller, self.github, REPO, self.config, clock=self.clock)
        self.assertEqual(self.intake.run_once()["approved"], 0)
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "cancelled")

    def test_event_during_read_prevents_old_commit_without_holding_controller_lock(self):
        head = self.ready()
        self.intake.state.dirty(1, head=head)
        self.intake._discovery_at = self.clock() + 1000
        original = self.github.admission_snapshot
        started, release = threading.Event(), threading.Event()

        def slow(*args, **kwargs):
            snapshot = original(*args, **kwargs)
            started.set()
            self.assertTrue(release.wait(3))
            return snapshot

        self.github.admission_snapshot = slow
        thread = threading.Thread(target=self.intake.run_once)
        thread.start()
        try:
            self.assertTrue(started.wait(3))
            self.assertFalse(self.controller.status().get("snapshot"))
            self.controller.cancel(REPO, 1, "kim-em", head_sha=head)
            self.event("status", {"sha": head, "context": "build"})
            self.assertEqual(self.intake.state.summary()["pending"], 1)
        finally:
            release.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.controller.inputs(), [])
        self.assertEqual(self.intake.state.summary()["pending"], 0)
        self.github.admission_snapshot = original
        self.intake.run_once()
        self.assertEqual(self.controller.inputs(), [])

    def test_real_quota_deadline_survives_restart_and_resumes_same_owner(self):
        self.ready()
        original = self.github.admission_snapshot
        until = self.clock() + 7200

        def limited(*args, **kwargs):
            raise RateLimited("core quota", retry_at=until, resource="core")

        self.github.admission_snapshot = limited
        self.intake.run_once()
        self.restart()
        self.assertEqual(self.intake.run_once()["evaluated"], 0)
        self.assertEqual(self.intake.state.summary()["next_attempt_at"], until)
        self.github.admission_snapshot = original
        self.clock.advance(7200)
        self.assertEqual(self.intake.run_once()["approved"], 1)

    def test_lowering_the_floor_releases_waits_recorded_under_the_old_one(self):
        self.ready()
        self.github.client = GitHubClient(None, lambda *args: (200, {}, b"{}"), clock=self.clock)
        original = self.github.admission_snapshot
        until = self.clock() + 3600

        def floored(*args, **kwargs):
            raise RequestDeferred("floor", retry_at=until, resource="core:background")

        self.github.admission_snapshot = floored
        self.intake.run_once()
        self.assertEqual(self.intake.state.summary()["next_attempt_at"], until)
        self.github.admission_snapshot = original
        self.assertEqual(self.intake.run_once()["evaluated"], 0, "held until the reset under the old floor")
        self.controller.set_setting("github_background_floor", 100, "operator")
        self.assertEqual(self.intake.run_once()["approved"], 1)
        self.assertEqual(self.github.client.background_floor, 100)
        self.assertNotIn("core:background", self.controller.store.get_setting(self.intake.state.resource_key, {}))

    def test_discovery_server_cooldown_protects_new_dirty_work_after_restart(self):
        self.ready()
        until = self.clock() + 7200
        calls = []

        def limited_transport(*args):
            calls.append(args)
            return 403, {"retry-after": "7200"}, b'{"message":"secondary rate limit"}'

        self.github.client = GitHubClient(None, limited_transport, clock=self.clock)
        original_listing = self.github.list_open_pull_requests

        def discovery(*args, **kwargs):
            self.github.client.get_json("discovery")
            return []

        self.github.list_open_pull_requests = discovery
        self.assertEqual(self.intake.run_once()["deferred"], 1)
        self.assertIsNone(self.intake.state.get(1), "discovery failed before observing any PR")
        self.assertEqual(self.controller.store.get_setting(self.intake.state.resource_key), {"secondary": until})

        def recovered_transport(*args):
            calls.append(args)
            return 200, {}, b"{}"

        self.github.client = GitHubClient(None, recovered_transport, clock=self.clock)
        self.restart()
        original_snapshot = self.github.admission_snapshot

        def snapshot(*args, **kwargs):
            self.github.client.get_json("new-dirty-head")
            return original_snapshot(*args, **kwargs)

        self.github.admission_snapshot = snapshot
        self.intake.invalidate(1)
        self.assertEqual(self.intake.run_once()["approved"], 0)
        self.assertEqual(len(calls), 1, "new PR reads must respect the restored discovery cooldown")
        self.assertEqual(self.intake.state.summary()["next_attempt_at"], until)
        self.assertEqual(self.controller.store.get_setting(self.intake.state.resource_key), {"secondary": until})
        self.clock.advance(7200)
        self.github.list_open_pull_requests = original_listing
        self.assertEqual(self.intake.run_once()["approved"], 1)
        self.assertEqual(len(calls), 2)

    def test_poison_pr_does_not_block_other_prs_and_failure_is_not_completed(self):
        self.ready(1)
        self.ready(2)
        self.github.fail_next["admission_snapshot"] = 1
        result = self.intake.run_once()
        self.assertEqual((result["approved"], result["pending"]), (1, 1))
        self.assertEqual(self.intake.state.get(1)["evaluated_generation"], 0)
        self.clock.advance(31)
        self.assertEqual(self.intake.run_once()["approved"], 1)

    def test_inference_hold_does_not_prevent_deterministic_intake(self):
        self.ready()
        self.controller._set_state("inference_hold", {"since": self.clock(), "last_error": "providers down"})
        self.assertEqual(self.intake.run_once()["approved"], 1)
        self.assertIsNotNone(self.controller.status()["inference_hold"])

    def test_manual_priority_is_not_reset_by_policy_reevaluation(self):
        self.ready()
        self.intake.run_once()
        self.controller.set_priority(REPO, 1, 42)
        self.intake.invalidate(1)
        self.intake.run_once()
        self.assertEqual(self.controller.inputs()[0]["priority"], 42)

    def test_edit_removing_scoreboard_marker_invalidates_and_revokes(self):
        self.ready()
        self.intake.run_once()
        old_body = self.github.review_comments[1][0]["body"]
        self.github.review_comments[1][0]["body"] = "Review withdrawn."
        self.event(
            "issue_comment",
            {
                "action": "edited",
                "issue": {"number": 1, "pull_request": {}},
                "comment": {"body": "Review withdrawn."},
                "changes": {"body": {"from": old_body}},
            },
        )
        self.assertEqual(self.intake.run_once()["revoked"], 1)
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "cancelled")

    def test_policy_change_is_not_fresh_authorization_after_withdrawal(self):
        self.ready()
        self.intake.run_once()
        self.controller.cancel(REPO, 1, "kim-em")
        changed = AdmissionPolicy(
            rubrics=self.config.rubrics, prefix="TauCeti/", allow_files=["TauCeti.lean"], signers=Signers.unchecked()
        )
        self.intake = AdmissionPoller(self.controller, self.github, REPO, changed, clock=self.clock)
        self.assertEqual(self.intake.run_once()["approved"], 0)
        self.assertEqual(self.controller.inputs()[0]["state"], "cancelled")

    def test_missing_source_refusal_is_readmitted_through_a_fresh_admission_read(self):
        for number in (1, 2):
            head = self.github.create_pr(number, {f"TauCeti/P{number}.lean": "module\nimport TauCeti.Later\n"})
            self.review(number, comment=10 + number)
            for context in ("build", "scope"):
                self.github.statuses[(head, context)] = Status("success", "", "", self.clock(), None)
        self.assertEqual(self.intake.run_once()["approved"], 2)
        self.controller.tick()
        self.assertEqual([r["reason"] for r in self.controller.inputs()], ["missing-source"] * 2)
        self.intake.run_once()
        self.assertEqual(self.intake.state.get(1)["disposition"], "withdrawn")
        self.github.prs[2]["state"] = "closed"
        self.intake.invalidate(2)
        self.intake.run_once()
        self.assertEqual(self.intake.state.get(2)["disposition"], "closed")
        refused = self.controller.input_for(REPO, 1)
        approved_at = refused["approved_at"]
        self.repo.advance_main({"TauCeti/Later.lean": "module\ndef later := 1\n"})
        self.controller.tick()
        row = self.controller.input_for(REPO, 1)
        self.assertEqual((row["state"], row["reason"]), ("cancelled", "missing-source-recheck"))
        self.assertFalse(self.intake.is_current(1, row["head_sha"]), "admission reads the PR again first")
        self.assertEqual(self.controller.input_for(REPO, 2)["reason"], "closed", "a closed PR leaves the recheck")
        # Admission restores the input only when its fresh read would admit the head as it stands.
        self.github.labels[1] = {"hold"}
        self.assertEqual(self.intake.run_once()["approved"], 0)
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "cancelled")
        self.github.labels[1] = set()
        self.intake.invalidate(1)
        self.assertEqual(self.intake.run_once()["approved"], 0)
        self.assertEqual(self.intake.state.get(1)["disposition"], "readmitted")
        row = self.controller.input_for(REPO, 1)
        self.assertEqual((row["id"], row["state"], row["approved_at"]), (refused["id"], "waiting", approved_at))
        self.controller.tick()
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "inserted")
        self.assertEqual(self.controller.status()["counters"].get("missing_source_rechecks"), 1)

    def test_a_blocking_label_whose_delivery_was_missed_holds_until_it_goes(self):
        self.ready()
        self.intake.run_once()
        approved = self.controller.input_for(REPO, 1)
        self.github.labels[1] = {"wip"}  # no delivery: only admission's next read sees it
        self.github.statuses.pop((approved["head_sha"], "scope"))  # held whatever the evaluation decides
        self.intake.invalidate(1)
        self.intake.run_once()
        row = self.controller.input_for(REPO, 1)
        self.assertEqual((row["id"], row["state"], row["blocked_labels"]), (approved["id"], "waiting", '["wip"]'))
        self.ready_statuses(approved["head_sha"])
        self.intake.invalidate(1)
        self.intake.run_once()
        self.controller.tick()
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "waiting")
        self.github.labels[1] = set()
        self.intake.invalidate(1)
        self.intake.run_once()
        self.controller.tick()
        row = self.controller.input_for(REPO, 1)
        self.assertEqual(
            (row["id"], row["state"], row["approved_at"]), (approved["id"], "inserted", approved["approved_at"])
        )

    def test_manual_reapproval_clears_withdrawal_intent(self):
        head = self.ready()
        self.intake.run_once()
        self.controller.cancel(REPO, 1, "kim-em")
        self.controller.approve(REPO, 1, head, "kim-em", evidence={"kind": "issue_comment"})
        self.assertEqual(self.intake.state.get(1)["cancelled_head_sha"], "")
        self.intake.run_once()
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "waiting")

    def human_approval(self, *, files=None, admin=True):
        head = self.github.create_pr(1, files or {"scripts/ci-helper.py": "# infrastructure\n"})
        self.github.admins.add("human")
        self.github.user_ids["human"] = 42
        evidence = {
            "kind": "issue_comment",
            "admin": admin,
            "actor_id": 42,
            "actor_login": "human",
            "head_sha": head,
            "merge_base_sha": self.github.pr_merge_base(REPO, 1, head),
        }
        self.controller.approve(REPO, 1, head, "human", evidence=evidence)
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "waiting")
        return head

    def test_human_owned_pr_keeps_live_admin_approval_without_machine_scoreboard(self):
        head = self.human_approval()
        result = self.intake.run_once()
        self.assertEqual(result["revoked"], 0)
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "waiting")
        self.assertTrue(self.intake.is_current(1, head))
        self.assertEqual(json.loads(self.controller.input_for(REPO, 1)["evidence"])["actor_id"], 42)
        self.assertEqual(
            json.loads(self.intake.state.get(1)["decision"])["reason"], "human-owned paths approved by repository admin"
        )

    def test_human_exception_does_not_waive_machine_review_or_stale_authority(self):
        for case in (
            "not-admin",
            "role-removed",
            "mathematics",
            "mixed",
            "stale-base",
            "negative-review",
            "wrong-head",
            "reused-login",
        ):
            with self.subTest(case=case):
                if self.controller.input_for(REPO, 1):
                    self.controller.cancel(REPO, 1, "fixture")
                self.github.review_comments.pop(1, None)
                files = {"TauCeti/P1.lean": "-- math\n"} if case == "mathematics" else None
                if case == "mixed":
                    files = {"TauCeti/P1.lean": "-- math\n", "scripts/ci-helper.py": "# infra\n"}
                self.human_approval(files=files, admin=case != "not-admin")
                if case == "role-removed":
                    self.github.admins.remove("human")
                elif case == "reused-login":
                    self.github.user_ids["human"] = 99
                elif case in ("stale-base", "wrong-head"):
                    current = self.controller.input_for(REPO, 1)
                    evidence = json.loads(current["evidence"])
                    evidence["merge_base_sha" if case == "stale-base" else "head_sha"] = "f" * 40
                    self.controller.store.update("inputs", {"id": current["id"]}, evidence=json.dumps(evidence))
                elif case == "negative-review":
                    self.review(state="red")
                self.intake.invalidate(1)
                self.intake.run_once()
                self.assertEqual(self.controller.input_for(REPO, 1)["state"], "cancelled")

    def large_refactor_approval(self, *, files=None, labelled=True, bump=True, admin=True):
        """An admin's exact-head `bors r+` on a large refactor that also bumps the Lake pins."""
        files = files or {"TauCeti/P1.lean": "-- renamed projections\n", "lean-toolchain": "v-next\n"}
        head = self.human_approval(files=files, admin=admin)
        if labelled:
            self.github.large_refactor_heads = {head}
            self.github.labels[1] = {"large-refactor"}
        self.github.bump_verdicts = {head: bump}
        return head

    def test_admin_approved_large_refactor_is_kept_despite_a_negative_scoreboard(self):
        head = self.large_refactor_approval()
        self.review(state="red")
        result = self.intake.run_once()
        self.assertEqual(result["revoked"], 0)
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "waiting")
        self.assertTrue(self.intake.is_current(1, head))
        decision = json.loads(self.intake.state.get(1)["decision"])
        self.assertEqual(decision["reason"], "large refactor approved by repository admin")
        waiver = decision["evidence"]["large_refactor_approval"]
        self.assertEqual((waiver["actor_id"], waiver["head_sha"], waiver["bump_guard"]), (42, head, True))
        self.assertIn(("bump_guard", (head,)), self.github.calls)
        # Admin permission was established once, when the command was recorded; admission reads none.
        self.assertNotIn("repository_admin", [name for name, _ in self.github.calls])
        # The emergency lane sees a live approved input, so it no longer refuses `not-approved`.
        self.controller.set_setting("emergency_enabled", True, "t")
        request = self.controller.request_emergency(REPO, 1, "human", surface="test")
        self.assertTrue(request["accepted"], request)
        self.intake.run_once()
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "waiting")

    def test_library_only_large_refactor_needs_no_bump_check(self):
        self.large_refactor_approval(files={"TauCeti/P1.lean": "-- renamed projections\n"}, bump=False)
        self.intake.run_once()
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "waiting")
        self.assertNotIn("bump_guard", [name for name, _ in self.github.calls])

    def test_large_refactor_waiver_stays_narrow(self):
        for case in (
            "unlabelled",
            "not-admin",
            "stale-base",
            "wrong-head",
            "bump-fails",
            "lakefile",
            "root-file",
            "new-file-cap",
        ):
            with self.subTest(case=case):
                if self.controller.input_for(REPO, 1):
                    self.controller.cancel(REPO, 1, "fixture")
                self.github.review_comments.pop(1, None)
                files = None
                if case == "lakefile":
                    files = {"TauCeti/P1.lean": "-- x\n", "lakefile.toml": "# changed\n"}
                elif case == "root-file":
                    files = {"TauCeti/P1.lean": "-- x\n", "TauCeti.lean": "import TauCeti.P1\n"}
                elif case == "new-file-cap":
                    lines = diff_guard.ci_git.NEW_FILE_LINE_CAP + 50  # the one cap the label never lifts
                    files = {"TauCeti/Big.lean": "".join(f"-- {i}\n" for i in range(lines))}
                self.large_refactor_approval(
                    files=files, labelled=case != "unlabelled", bump=case != "bump-fails", admin=case != "not-admin"
                )
                if case in ("stale-base", "wrong-head"):
                    current = self.controller.input_for(REPO, 1)
                    evidence = json.loads(current["evidence"])
                    evidence["merge_base_sha" if case == "stale-base" else "head_sha"] = "f" * 40
                    self.controller.store.update("inputs", {"id": current["id"]}, evidence=json.dumps(evidence))
                self.review(state="red")
                self.intake.invalidate(1)
                self.intake.run_once()
                self.assertEqual(self.controller.input_for(REPO, 1)["state"], "cancelled")

    def test_unreadable_bump_check_defers_the_large_refactor_waiver(self):
        head = self.large_refactor_approval(bump=None)
        self.review(state="red")
        self.assertTrue(self.intake.run_once()["errors"])
        self.assertFalse(self.intake.is_current(1, head))
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "waiting")

    def test_permission_read_failure_defers_human_approval_and_blocks_insertion(self):
        head = self.human_approval()
        original = self.github.repository_admin

        def unavailable(*args, **kwargs):
            raise GitHubUnavailable("permission service unavailable")

        self.github.repository_admin = unavailable
        self.addCleanup(setattr, self.github, "repository_admin", original)
        self.assertTrue(self.intake.run_once()["errors"])
        self.assertFalse(self.intake.is_current(1, head))
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "waiting")
        self.github.repository_admin = original

    def test_bookkeeping_during_permission_read_does_not_restart_human_evaluation(self):
        self.human_approval()
        original = self.github.repository_admin

        def update_bookkeeping(*args, **kwargs):
            current = self.controller.input_for(REPO, 1)
            self.controller.store.update("inputs", {"id": current["id"]}, priority=7, passes_waited=3)
            return original(*args, **kwargs)

        self.github.repository_admin = update_bookkeeping
        self.intake.run_once()
        self.assertEqual(self.intake.state.get(1)["generation"], self.intake.state.get(1)["evaluated_generation"])
        self.assertEqual(self.controller.input_for(REPO, 1)["priority"], 7)

    def test_withdrawal_during_permission_read_cannot_be_reauthorized(self):
        self.human_approval()
        original = self.github.repository_admin

        def withdraw(*args, **kwargs):
            self.controller.cancel(REPO, 1, "human")
            return original(*args, **kwargs)

        self.github.repository_admin = withdraw
        self.intake.run_once()
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "cancelled")
        self.assertFalse(json.loads(self.intake.state.get(1)["decision"])["review_safe"])

    def test_permission_quota_wait_preserves_deadline_and_human_intent(self):
        head = self.human_approval()
        original = self.github.repository_admin
        self.addCleanup(setattr, self.github, "repository_admin", original)
        deadline = self.clock() + 600

        def deferred(*args, **kwargs):
            raise RequestDeferred("quota wait", retry_at=deadline, resource="core")

        self.github.repository_admin = deferred
        result = self.intake.run_once()
        self.assertEqual(result["deferred"], 1)
        self.assertEqual(result["errors"], [])
        self.assertEqual(self.intake.state.get(1)["next_attempt_at"], deadline)
        self.assertFalse(self.intake.is_current(1, head))
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "waiting")

    def test_pin_only_pr_keeps_normal_machine_review_requirement(self):
        self.config = AdmissionPolicy(
            rubrics=self.config.rubrics, prefix="TauCeti/", allow_files=["lean-toolchain"], signers=Signers.unchecked()
        )
        self.intake = AdmissionPoller(self.controller, self.github, REPO, self.config, clock=self.clock)
        self.human_approval(files={"lean-toolchain": "leanprover/lean4:v4.36.0-rc2\n"})
        self.intake.run_once()
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "cancelled")

    def test_human_approved_input_reaches_staging_but_failed_scope_cannot_publish(self):
        head = self.human_approval()
        self.intake.run_once()
        self.controller.tick()
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "inserted")
        observation = feeds.observation_feed(feeds.feed_source(self.controller), REPO, "main")
        self.assertEqual(
            observation["scope_approvals"],
            [{"pr": 1, "actor_id": 42, "head_sha": head, "merge_base_sha": self.github.pr_merge_base(REPO, 1, head)}],
        )
        self.assertEqual(len(self.github.runs), 1)
        before = self.repo.main_sha()
        self.github.complete_runs()
        run = self.github.runs[0]
        self.github.statuses[(run.head_sha, "scope")] = Status("failure", "", "", self.clock(), run.run_id)
        self.controller.handle_event("status", {"sha": run.head_sha, "context": "scope"})
        self.controller.tick()
        self.assertEqual(self.repo.main_sha(), before)

    def test_main_event_during_source_read_fences_the_decision(self):
        head = self.ready()
        self.intake.state.dirty(1, head=head)
        self.intake._discovery_at = self.clock() + 1000
        original = self.github.admission_snapshot
        reads = []

        def changed(*args, **kwargs):
            snapshot = original(*args, **kwargs)
            reads.append(snapshot)
            if len(reads) == 1:
                self.event("push", {"ref": "refs/heads/main", "after": "f" * 40})
            return snapshot

        self.github.admission_snapshot = changed
        self.intake.run_once()
        self.assertEqual(len(reads), 2, "the pre-event result must be replaced by a fresh read")
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "waiting")

    def test_normal_main_advance_does_not_reevaluate_an_unchanged_diff(self):
        self.ready()
        self.intake.run_once()
        self.repo.commit_branch(
            {"README.md": "new main\n"}, "advance", start=self.repo.main_sha(), push_to="refs/heads/main"
        )
        self.event("push", {"ref": "refs/heads/main", "after": self.repo.main_sha()})
        self.assertEqual(self.intake.run_once()["evaluated"], 0)

    def test_failed_atomic_admission_rolls_back_and_retries_without_duplicate_input(self):
        self.ready()
        complete = self.intake.state.complete

        def interrupted(*args, **kwargs):
            raise RuntimeError("interruption after input insert")

        self.intake.state.complete = interrupted
        self.intake.run_once()
        self.assertEqual(self.controller.inputs(), [])
        self.intake.state.complete = complete
        self.clock.advance(31)
        self.assertEqual(self.intake.run_once()["approved"], 1)
        self.restart()
        self.assertEqual(self.intake.run_once()["approved"], 0)
        self.assertEqual(len(self.controller.inputs()), 1)

    def test_primary_evaluation_progresses_beyond_the_old_invocation_cap(self):
        self.ready()
        for number in range(2, 152):
            self.github.prs[number] = dict(self.github.prs[1], number=number)
            self.github.labels[number] = set()
            self.review(number, comment=1000 + number)
        result = self.intake.run_once()
        self.assertEqual((result["approved"], result["pending"]), (151, 0))
        self.assertEqual(len(self.controller.inputs("waiting")), 151)

    def recovery(self, *, head=None, author="tau-ceti-bors[bot]", stalled=False):
        head = head or self.github.prs[1]["head_sha"]
        marker = "tauceti-merge-stalled" if stalled else "tauceti-rebase"
        self.github.review_comments[1].append(
            {
                "id": 50,
                "user": {"login": author},
                "body": f"Merge-queue recovery for head `{head}`: repair needed\n\n<!--{marker}:v1 {head}-->",
            }
        )

    def test_trusted_current_head_recovery_holds_survive_the_move_from_sweep(self):
        self.ready()
        self.recovery()
        self.assertEqual(self.intake.run_once()["approved"], 0)
        self.assertEqual(self.controller.inputs(), [])
        labels = [json.loads(row["payload"]) for row in self.controller.store.rows("outbox", {"kind": "labels"})]
        self.assertTrue(any("needs-rebase" in row["add"] for row in labels))
        self.assertIn("trusted recovery", json.loads(self.intake.state.get(1)["decision"])["reason"])

    def test_an_untrusted_recovery_marker_does_not_create_a_hold(self):
        self.ready()
        self.recovery(author="contributor")
        self.assertEqual(self.intake.run_once()["approved"], 1)

    def test_stale_recovery_label_cleanup_is_bound_to_the_current_head_and_generation(self):
        self.ready()
        self.recovery(head="a" * 40)
        self.github.labels[1].add("needs-rebase")
        self.assertEqual(self.intake.run_once()["approved"], 1)
        entry = next(
            row
            for row in self.controller.store.rows("outbox", {"kind": "labels"})
            if "needs-rebase" in json.loads(row["payload"])["remove"]
        )
        self.intake.invalidate(1)
        result = self.controller._perform(entry["kind"], json.loads(entry["payload"]), self.clock())
        self.assertEqual(result, "stale-admission")
        self.assertIn("needs-rebase", self.github.labels[1])

    def test_new_review_revocation_is_selected_ahead_of_an_existing_backlog(self):
        self.ready(1)
        self.intake.run_once()
        self.ready(2)
        self.ready(3)
        self.ready(4)
        original = self.github.admission_snapshot
        reads = []

        def observe(repo, number, **kwargs):
            snapshot = original(repo, number, **kwargs)
            reads.append(number)
            if number == 2:
                self.review(1, state="blocking_block", round=2)
                self.intake.invalidate(1)
            return snapshot

        self.github.admission_snapshot = observe
        self.intake.request_discovery()
        self.intake.run_once()
        self.assertLess(reads.index(1), reads.index(4), "new revocations must not wait for the old pass list")
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "cancelled")

    def test_an_emergency_request_is_evaluated_again_ahead_of_every_urgent_backlog(self):
        for number in (1, 2, 3, 4):
            self.ready(number)
        self.intake.run_once()
        self.assertEqual(sorted(row["number"] for row in self.controller.inputs()), [1, 2, 3, 4])
        # A canonical advance makes every PR urgent at once.
        for number in (1, 2, 3, 4):
            self.intake.invalidate(number)
        current = self.intake.state.get(3)
        self.controller.set_setting("emergency_enabled", True, "t")
        request = self.controller.request_emergency(REPO, 3, "kim-em", surface="test")
        self.assertTrue(request["accepted"], request)
        work = self.intake.state.get(3)
        self.assertGreater(work["generation"], current["generation"], "the request itself is fresh work")
        self.assertEqual(work["head_sha"], self.github.prs[3]["head_sha"])
        for kwargs in ({"prefer_urgent": True}, {"prefer_urgent": False}, {"urgent_only": True}):
            self.assertEqual(self.intake.state.next_due(**kwargs)["number"], 3, kwargs)
        reads = []
        original = self.github.admission_snapshot

        def observe(repo, number, **kwargs):
            reads.append(number)
            return original(repo, number, **kwargs)

        self.github.admission_snapshot = observe
        self.intake.run_once()
        self.assertEqual(reads[0], 3)
        self.assertTrue(self.intake.is_current(3, self.github.prs[3]["head_sha"]))

    def test_an_already_current_emergency_request_still_gets_a_fresh_evaluation(self):
        head = self.ready(1)
        self.intake.run_once()
        self.assertTrue(self.intake.is_current(1, head))
        self.controller.set_setting("emergency_enabled", True, "t")
        self.assertTrue(self.controller.request_emergency(REPO, 1, "kim-em", surface="test")["accepted"])
        self.assertFalse(self.intake.is_current(1, head))
        before = len(self.controller.store.journal_entries("admission-evaluated"))
        self.intake.run_once()
        self.assertEqual(len(self.controller.store.journal_entries("admission-evaluated")), before + 1)
        self.assertTrue(self.intake.is_current(1, head))

    def test_evaluations_and_discovery_passes_journal_where_their_time_went(self):
        self.ready(1)
        self.ready(2)
        self.intake.run_once()
        entries = self.controller.store.journal_entries("admission-evaluated")
        self.assertEqual(len(entries), 2)
        for entry in entries:
            detail = entry["detail"]
            for key in ("seconds", "read_seconds", "fetch_seconds", "lock_seconds"):
                self.assertIsInstance(detail[key], float, key)
                self.assertGreaterEqual(detail[key], 0, key)
            self.assertLessEqual(detail["read_seconds"], detail["seconds"])
        (discovered,) = self.controller.store.journal_entries("admission-discovered")
        self.assertEqual(discovered["detail"]["prs"], 2)
        self.assertGreaterEqual(discovered["detail"]["pages"], 1)
        self.assertGreaterEqual(discovered["detail"]["seconds"], discovered["detail"]["evaluation_seconds"])

    def test_a_discovery_pass_resumed_after_a_quota_wait_reports_all_its_pages(self):
        self.ready(1)
        original = self.github.list_open_pull_requests
        calls = []

        def paged(repo, **kwargs):
            calls.append(1)
            kwargs["on_page"]([])
            if len(calls) == 1:
                raise RequestDeferred("wait", retry_at=self.clock(), resource="graphql:background")
            return original(repo, **kwargs)

        self.github.list_open_pull_requests = paged
        self.intake.run_once()
        self.intake.run_once()
        (discovered,) = self.controller.store.journal_entries("admission-discovered")
        self.assertGreaterEqual(discovered["detail"]["pages"], 3, "both calls' pages")
        self.assertIsNone(self.intake._discovery_timing)

    def test_pending_review_change_cannot_be_inserted_while_its_read_is_quota_blocked(self):
        self.ready()
        self.intake.run_once()
        self.review(state="blocking_block", round=2)
        self.intake.invalidate(1)
        until = self.clock() + 7200

        def limited(*args, **kwargs):
            raise RateLimited("review quota", retry_at=until, resource="core")

        self.github.admission_snapshot = limited
        self.intake.run_once()
        self.controller.tick()
        self.assertEqual(self.controller.input_for(REPO, 1)["state"], "waiting")
        self.assertEqual(self.controller.store.count("members"), 0)


if __name__ == "__main__":
    unittest.main()
