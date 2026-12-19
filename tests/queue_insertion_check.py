"""The check before an approved head joins a batch: inert when off, holds on changed or unreadable inputs."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tauceti_queue.admission import AdmissionPolicy, AdmissionPoller
from tauceti_queue.fakes import make_controller
from tauceti_queue.ports import Status
from tauceti_queue.signers import Signers

REPO = "TauCetiProject/TauCeti"


class InsertionCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.controller, self.github, self.repo, self.clock = make_controller(self.tmp.name)
        self.addCleanup(lambda: self.controller.store.close())
        self.config = AdmissionPolicy(
            rubrics=["correctness", "reuse"], prefix="TauCeti/", allow_files=[], signers=Signers.unchecked()
        )
        self.intake = AdmissionPoller(self.controller, self.github, REPO, self.config, clock=self.clock)

    def board(self, number=1, state="green"):
        head = self.github.prs[number]["head_sha"]
        ts = datetime.fromtimestamp(self.clock(), UTC).isoformat()
        meta = {
            "head_sha": head,
            "merge_base_sha": self.github.pr_merge_base(REPO, number, head),
            "round": 1,
            "ts": ts,
            "mode": "commit",
            "states": {r: state for r in self.config.rubrics},
        }
        body = "<!--tauceti-scoreboard-->\n<!--tauceti-meta:v1 " + json.dumps(meta) + "-->"
        self.github.review_comments[number] = [{"id": 10, "created_at": ts, "updated_at": ts, "body": body}]

    def approved(self, number=1):
        head = self.github.create_pr(number, {f"TauCeti/P{number}.lean": f"-- {number}\n"})
        self.board(number)
        for context in ("build", "scope"):
            self.github.statuses[(head, context)] = Status("success", "", "", self.clock(), None)
        self.assertEqual(self.intake.run_once()["approved"], 1)
        return head

    def reads(self):
        return [c for c in self.github.calls if c[0] == "admission_insertion_source"]

    def counter(self, name):
        return self.controller.status()["counters"].get(name, 0)

    def test_off_by_default_reads_nothing(self):
        self.assertFalse(self.controller.setting("admission_insertion_check"))
        self.approved()
        self.controller.tick()
        self.assertEqual(self.controller.inputs()[0]["state"], "inserted")
        self.assertEqual(self.reads(), [])

    def test_unchanged_inputs_are_inserted(self):
        self.controller.set_setting("admission_insertion_check", True, "test")
        self.approved()
        self.controller.tick()
        self.assertEqual(self.controller.inputs()[0]["state"], "inserted")
        self.assertEqual(len(self.reads()), 1)
        self.assertEqual(self.counter("insertion_checks_passed"), 1)

    def test_a_revocation_whose_webhook_was_lost_never_reaches_a_batch(self):
        self.controller.set_setting("admission_insertion_check", True, "test")
        self.approved()
        self.clock.advance(60)
        self.board(state="red")  # no delivery: admission's records still say green
        self.assertTrue(self.intake.is_current(1, self.github.prs[1]["head_sha"]))
        self.controller.tick()
        row = self.controller.inputs()[0]
        self.assertEqual((row["state"], row["last_probe"]), ("waiting", "admission-recheck"))
        self.assertEqual(self.controller.store.count("members"), 0)
        self.assertEqual(self.counter("insertion_checks_held"), 1)
        self.assertEqual(len(self.controller.store.journal_entries("insertion-check-held")), 1)
        # The PR is evaluated again, and the red scoreboard withdraws it.
        self.assertFalse(self.intake.is_current(1, self.github.prs[1]["head_sha"]))
        self.intake.run_once()
        self.assertEqual(self.controller.inputs()[0]["state"], "cancelled")

    def test_an_expired_signer_listing_holds_a_waiting_approval_until_the_team_is_listed_again(self):
        for check in (False, True):
            with self.subTest(insertion_check=check):
                self.controller.set_setting("admission_insertion_check", check, "test")
                number, listing = 2 + check, [["reviewer"]]

                def fetch(listing=listing):
                    if isinstance(listing[0], Exception):
                        raise listing[0]
                    return listing[0]

                self.config = AdmissionPolicy(
                    rubrics=["correctness", "reuse"],
                    prefix="TauCeti/",
                    allow_files=[],
                    signers=Signers(fetch, label="test", clock=self.clock),
                )
                self.intake = AdmissionPoller(self.controller, self.github, REPO, self.config, clock=self.clock)
                head = self.github.create_pr(number, {f"TauCeti/P{number}.lean": f"-- {number}\n"})
                self.board(number)
                self.github.review_comments[number][0]["user"] = {"login": "reviewer"}
                for context in ("build", "scope"):
                    self.github.statuses[(head, context)] = Status("success", "", "", self.clock(), None)
                self.assertEqual(self.intake.run_once()["approved"], 1)
                revision = self.config.revision
                self.clock.advance(4000)  # past the listing's age limit, with the team unlistable
                listing[0] = RuntimeError("404")
                summary = self.intake.run_once()
                self.assertEqual((summary["evaluated"], summary["revoked"]), (0, 0))
                self.assertEqual(self.config.revision, revision)  # the approval is kept, not re-evaluated
                self.assertFalse(self.intake.is_current(number, head))
                self.controller.tick()
                row = next(r for r in self.controller.inputs() if r["number"] == number)
                self.assertEqual(row["state"], "waiting")
                self.assertEqual(self.controller.store.count("members"), check)  # only the earlier subtest's
                if check:
                    self.assertIn("signers", self.intake.insertion_check(number, head))
                self.clock.advance(120)
                listing[0] = ["Reviewer"]
                self.assertEqual(self.intake.run_once()["evaluated"], 0)
                self.assertTrue(self.intake.is_current(number, head))
                self.controller.tick()
                row = next(r for r in self.controller.inputs() if r["number"] == number)
                self.assertEqual(row["state"], "inserted")

    def listed_approval(self, number=2):
        """An approval whose board `reviewer` posted, under a listing the returned cell holds."""
        listing = [["reviewer"]]

        def fetch():
            if isinstance(listing[0], Exception):
                raise listing[0]
            return listing[0]

        self.config = AdmissionPolicy(
            rubrics=["correctness", "reuse"],
            prefix="TauCeti/",
            allow_files=[],
            signers=Signers(fetch, label="test", clock=self.clock),
        )
        self.intake = AdmissionPoller(self.controller, self.github, REPO, self.config, clock=self.clock)
        head = self.github.create_pr(number, {f"TauCeti/P{number}.lean": f"-- {number}\n"})
        self.board(number)
        self.github.review_comments[number][0]["user"] = {"login": "reviewer"}
        for context in ("build", "scope"):
            self.github.statuses[(head, context)] = Status("success", "", "", self.clock(), None)
        self.assertEqual(self.intake.run_once()["approved"], 1)
        return head, listing

    def state(self, number=2):
        return next(r for r in self.controller.inputs() if r["number"] == number)["state"]

    def test_a_listing_that_returns_without_the_signer_never_admits_their_approval(self):
        head, listing = self.listed_approval()
        self.clock.advance(4000)
        listing[0] = RuntimeError("404")
        self.intake.run_once()
        self.clock.advance(120)
        listing[0] = ["new-reviewer"]
        # The controller may tick between the refresh and the next evaluation.
        self.config.signers.current()
        self.assertFalse(self.intake.is_current(2, head))
        self.controller.tick()
        self.assertEqual((self.state(), self.controller.store.count("members")), ("waiting", 0))
        summary = self.intake.run_once()  # discovery is not due: the listing change alone re-evaluates
        self.assertEqual((summary["evaluated"], summary["revoked"]), (1, 1))
        self.controller.tick()
        self.assertEqual((self.state(), self.controller.store.count("members")), ("cancelled", 0))

    def test_an_approval_waits_out_a_new_listing_that_still_names_its_signer(self):
        head, listing = self.listed_approval()
        self.clock.advance(700)  # past the refresh interval
        listing[0] = ["reviewer", "new-reviewer"]
        self.config.signers.current()
        self.assertFalse(self.intake.is_current(2, head))
        self.controller.tick()
        self.assertEqual(self.state(), "waiting")
        summary = self.intake.run_once()
        self.assertEqual((summary["evaluated"], summary["revoked"]), (1, 0))
        self.assertTrue(self.intake.is_current(2, head))
        self.controller.tick()
        self.assertEqual(self.state(), "inserted")

    def test_a_new_listing_reads_no_closed_pr_again(self):
        head, listing = self.listed_approval()
        self.github.create_pr(3, {"TauCeti/P3.lean": "-- 3\n"})
        self.github.prs[3]["state"] = "closed"
        self.intake.invalidate(3)
        self.intake.run_once()
        self.assertEqual(self.intake.state.get(3)["disposition"], "closed")
        self.clock.advance(700)
        listing[0] = ["reviewer", "new-reviewer"]
        before = len(self.github.calls)
        self.assertEqual(self.intake.run_once()["evaluated"], 1)
        read = [args[0] for name, args in self.github.calls[before:] if name == "admission_snapshot"]
        self.assertEqual(read, [2])
        self.assertTrue(self.intake.is_current(2, head))
        # Nor does a restart under the same listing, which finds the closed row's old listing saved.
        before = len(self.github.calls)
        self.intake = AdmissionPoller(self.controller, self.github, REPO, self.config, clock=self.clock)
        self.assertEqual(self.intake.run_once()["evaluated"], 0)
        self.assertNotIn("admission_snapshot", [name for name, _ in self.github.calls[before:]])
        # A restart under another policy still reads it.
        self.config = AdmissionPolicy(
            rubrics=["correctness"], prefix="TauCeti/", allow_files=[], signers=self.config.signers
        )
        before = len(self.github.calls)
        self.intake = AdmissionPoller(self.controller, self.github, REPO, self.config, clock=self.clock)
        self.intake.run_once()
        read = [args[0] for name, args in self.github.calls[before:] if name == "admission_snapshot"]
        self.assertEqual(sorted(read), [2, 3])

    def test_an_unreadable_source_holds_the_insertion(self):
        self.controller.set_setting("admission_insertion_check", True, "test")
        self.approved()

        def unavailable(repo, number, head):
            raise RuntimeError("GitHub is down")

        self.github.admission_insertion_source = unavailable
        self.controller.tick()
        self.assertEqual(self.controller.inputs()[0]["state"], "waiting")
        self.assertEqual(self.counter("insertion_checks_held"), 1)
        # Once GitHub answers again and nothing changed, it is evaluated and inserted.
        del self.github.admission_insertion_source
        self.intake.run_once()
        self.controller.tick()
        self.assertEqual(self.controller.inputs()[0]["state"], "inserted")

    def test_a_digest_that_never_matches_stops_reading_until_the_backoff_ends(self):
        self.controller.set_setting("admission_insertion_check", True, "test")
        self.approved()
        plain, reads = self.github._admission_source, []

        def differs(repo, number, head):
            reads.append(number)
            return {**plain(number), "body": "what the check reads, never what evaluation read"}

        self.github.admission_insertion_source = differs
        self.controller.tick()  # read differs: held, and the PR evaluated again
        self.intake.run_once()  # the evaluation reads the same inputs as before
        self.controller.tick()  # same evaluation: held without another read
        self.controller.tick()
        self.assertEqual(self.controller.inputs()[0]["state"], "waiting")
        self.assertEqual(self.counter("insertion_checks_held"), 3)
        self.assertEqual(len(reads), 1)
        self.clock.advance(self.controller.setting("approval_poll_interval_seconds") + 1)
        self.controller.tick()  # the backoff ended: read again, still held
        self.assertEqual(len(reads), 2)
        self.assertEqual(self.controller.inputs()[0]["state"], "waiting")

    def test_a_failed_listing_blocks_approval_only_once_the_rule_begins(self):
        """Before the `since` instant a failed listing decides by the `since` entry and approves, and
        /status says so; from the instant on it defers; a listing that succeeds decides as before."""
        cases = (
            ("failed before the rule", 3600, RuntimeError("HTTP 404"), 1, "inserted"),
            ("failed after the rule", -1, RuntimeError("HTTP 404"), 0, None),
            ("listed", 3600, ["reviewer"], 1, "inserted"),
        )
        for number, (name, start_in, answer, approved, state) in enumerate(cases, start=1):
            with self.subTest(name):
                tmp = tempfile.TemporaryDirectory()  # a controller of its own: no PR of another case
                self.addCleanup(tmp.cleanup)
                self.controller, self.github, self.repo, self.clock = make_controller(tmp.name)
                self.addCleanup(self.controller.store.close)

                def fetch(answer=answer):
                    if isinstance(answer, Exception):
                        raise answer
                    return answer

                signers = Signers(
                    fetch, label="test", extra={f"since:{int(self.clock() + start_in)}"}, clock=self.clock
                )
                self.config = AdmissionPolicy(
                    rubrics=["correctness", "reuse"], prefix="TauCeti/", allow_files=[], signers=signers
                )
                self.intake = AdmissionPoller(self.controller, self.github, REPO, self.config, clock=self.clock)
                head = self.github.create_pr(number, {f"TauCeti/P{number}.lean": f"-- {number}\n"})
                self.board(number)
                self.github.review_comments[number][0]["user"] = {"login": "reviewer"}
                for context in ("build", "scope"):
                    self.github.statuses[(head, context)] = Status("success", "", "", self.clock(), None)
                summary = self.intake.run_once()
                self.assertEqual(summary["approved"], approved)
                self.assertEqual(summary["deferred"] > 0, not approved)
                self.assertEqual(self.intake.is_current(number, head), bool(approved))
                self.controller.tick()
                rows = [r for r in self.controller.inputs() if r["number"] == number]
                self.assertEqual(rows[0]["state"] if rows else None, state)
                alerts = [a for a in self.controller.status()["alerts"] if "scoreboard signers" in a]
                if isinstance(answer, Exception):
                    self.assertEqual(len(alerts), 1)
                    self.assertIn("HTTP 404", alerts[0])
                    self.assertIn("approvals proceed" if approved else "every PR waits", alerts[0])
                else:
                    self.assertEqual(alerts, [])


if __name__ == "__main__":
    unittest.main()
