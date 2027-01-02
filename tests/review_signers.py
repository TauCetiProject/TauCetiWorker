"""Only a scoreboard signer's worker runs the Review phase; everyone else's leaves it out."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tauceti_worker import github
from tauceti_worker.work_units import want


class ReviewSigners(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.state = "active"
        patches = [
            mock.patch.object(github, "_github_me", lambda: "Alice"),
            mock.patch.object(github, "gh_run", self.gh_run),
            mock.patch.object(github.transport, "shared_read", lambda key, fetch, **_: fetch()),
            mock.patch.object(github, "log", lambda message: None),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def gh_run(self, argv, **_):
        self.calls.append(argv)
        if self.state is None:
            return subprocess.CompletedProcess(argv, 1, "", "gh: Not Found (HTTP 404)")
        if self.state == "rate-limited":
            return subprocess.CompletedProcess(argv, 1, "", "gh: API rate limit exceeded (HTTP 403)")
        return subprocess.CompletedProcess(argv, 0, self.state + "\n", "")

    def spec(self, value):
        patch = mock.patch.dict(os.environ, {"TAUCETI_SCOREBOARD_SIGNERS": value})
        patch.start()
        self.addCleanup(patch.stop)

    def test_tau_ceti_defaults_to_the_reviewers_team(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("TAUCETI_SCOREBOARD_SIGNERS", None)
            with mock.patch("tauceti_tools.project.active", lambda: None):
                team, start = github._signer_setting()
        self.assertEqual(team, "@TauCetiProject/reviewers")
        self.assertEqual(start, 1797526800)  # 2026-12-17T17:00:00Z

    def test_the_wildcard_restricts_nobody(self):
        self.spec("*")
        self.assertIsNone(github.signer_spec())
        self.assertTrue(want([], "review"))
        self.assertEqual(self.calls, [])

    def test_an_empty_setting_is_the_project_default(self):
        self.spec("")
        with mock.patch("tauceti_tools.project.active", lambda: None):
            self.assertEqual(github._signer_setting()[0], "@TauCetiProject/reviewers")

    def test_a_failed_membership_read_is_no_answer_and_is_not_kept(self):
        self.spec("@TauCetiProject/reviewers")
        kept = {}

        def shared_read(key, fetch, **_):
            if tuple(key) not in kept:
                kept[tuple(key)] = fetch()
            return kept[tuple(key)]

        logged = []
        with (
            mock.patch.object(github.transport, "shared_read", shared_read),
            mock.patch.object(github, "log", logged.append),
            mock.patch.dict(github._MEMBERSHIP_RETRY_AT, clear=True),
            mock.patch.object(github.time, "time", lambda: self.now),
        ):
            self.now, self.state = 1000.0, "rate-limited"
            self.assertIsNone(github.scoreboard_membership())
            self.assertFalse(want([], "review"))
            self.assertEqual(len(self.calls), 1)  # not asked again within the minute
            self.assertIn("rate limit", logged[0])
            self.assertNotIn("not a member", " ".join(logged))
            self.assertEqual(kept, {})
            self.now, self.state = 1061.0, "active"
            self.assertTrue(want([], "review"))
            self.state = None  # the kept answer stands until its fifteen minutes pass
            self.assertTrue(want([], "review"))

    def test_a_team_member_reviews_and_others_skip_review(self):
        self.spec("@TauCetiProject/reviewers")
        self.assertTrue(want([], "review"))
        self.assertIn("orgs/TauCetiProject/teams/reviewers/memberships/Alice", self.calls[0])
        for state in ("pending", None):
            with self.subTest(state=state):
                self.state = state
                self.assertFalse(want([], "review"))
                self.assertFalse(want(["review"], "review"))
        self.assertTrue(want([], "fix"))  # only Review is gated

    def test_a_login_list_needs_no_request(self):
        self.spec("bob, ALICE")
        self.assertTrue(github.signs_scoreboards())
        self.spec("bob")
        self.assertFalse(github.signs_scoreboards())
        self.assertEqual(self.calls, [])

    def test_until_the_rule_begins_every_account_signs(self):
        self.spec("bob since 2026-12-01T00:00:00Z")  # 1796083200
        with mock.patch.object(github.time, "time", lambda: 1796083199):
            self.assertIsNone(github.signer_spec())
            self.assertTrue(github.signs_scoreboards())
            self.assertIsNone(github.signer_logins())
        with mock.patch.object(github.time, "time", lambda: 1796083200):
            self.assertEqual(github.signer_spec(), "bob")
            self.assertFalse(github.signs_scoreboards())
            self.assertEqual(github.signer_logins(), {"bob", "since:1796083200"} | github.APP_SIGNERS)
        self.spec("bob since noon")  # an unreadable instant is no clause
        self.assertEqual(github.signer_logins(), {"bob"} | github.APP_SIGNERS)
        self.assertEqual(self.calls, [])

    def test_a_stage_selection_without_review_is_untouched(self):
        self.spec("bob")
        self.assertFalse(want(["fix"], "review"))
        self.assertTrue(want(["fix"], "fix"))


class SignedBoards(unittest.TestCase):
    BOARD = "<!--tauceti-scoreboard-->\n<!--tauceti-meta:v1 {}-->"

    def comments(self):
        return [
            {"body": self.BOARD, "user": {"login": "Alice"}},
            {"body": self.BOARD, "user": {"login": "mallory"}},
            {"body": self.BOARD, "user": {"login": "tauceti-review-poster[bot]"}},
            {"body": "a contest reply", "user": {"login": "mallory"}},
        ]

    def test_a_reviewer_worker_drops_outsider_boards(self):
        from tauceti_worker.review_state import signed_boards

        listing = subprocess.CompletedProcess([], 0, "Alice\nbob\n", "")
        with (
            mock.patch.dict(os.environ, {"TAUCETI_SCOREBOARD_SIGNERS": "@TauCetiProject/reviewers"}),
            mock.patch.object(github, "gh_run", lambda argv, **_: listing),
            mock.patch.object(github.transport, "shared_read", lambda key, fetch, **_: fetch()),
        ):
            kept = signed_boards(self.comments())
        self.assertEqual(
            [(c["body"][:4], c["user"]["login"]) for c in kept],
            [("<!--", "Alice"), ("<!--", "tauceti-review-poster[bot]"), ("a co", "mallory")],
        )

    def test_a_board_last_edited_before_the_rule_began_is_kept(self):
        from tauceti_worker.review_state import signed_boards

        comments = [
            {"body": self.BOARD, "user": {"login": "mallory"}, "updated_at": "2026-11-30T23:59:59Z"},
            {"body": self.BOARD, "user": {"login": "mallory"}, "updated_at": "2026-12-01T00:59:59+01:00"},
            {"body": self.BOARD, "user": {"login": "mallory"}, "updated_at": "2026-12-01T00:00:00Z"},
            {"body": self.BOARD, "user": {"login": "mallory"}, "updated_at": "2026-11-30T23:59:59"},
            {"body": self.BOARD, "user": {"login": "mallory"}},
            {"body": self.BOARD, "user": {"login": "Alice"}, "updated_at": "2026-12-02T00:00:00Z"},
        ]
        with (
            mock.patch.dict(os.environ, {"TAUCETI_SCOREBOARD_SIGNERS": "alice since 2026-12-01T00:00:00Z"}),
            mock.patch.object(github.time, "time", lambda: 1796083200 + 86400),
        ):
            self.assertEqual([comments.index(c) for c in signed_boards(comments)], [0, 1, 5])

    def test_a_worker_that_cannot_list_the_team_reads_every_board(self):
        from tauceti_worker.review_state import signed_boards

        denied = subprocess.CompletedProcess([], 1, "", "HTTP 404")
        with (
            mock.patch.dict(os.environ, {"TAUCETI_SCOREBOARD_SIGNERS": "@TauCetiProject/reviewers"}),
            mock.patch.object(github, "gh_run", lambda argv, **_: denied),
            mock.patch.object(github.transport, "shared_read", lambda key, fetch, **_: fetch()),
        ):
            self.assertEqual(len(signed_boards(self.comments())), 4)
        with mock.patch.dict(os.environ, {"TAUCETI_SCOREBOARD_SIGNERS": "*"}):
            self.assertEqual(len(signed_boards(self.comments())), 4)


class NativeSigners(unittest.TestCase):
    """On Forgejo the account, the team and the listing are that forge's own.

    The fake answers as Forgejo 17.0.2 does for an account that is not a site administrator: the
    organization's team list to any member of the organization (routers/api/v1/api.go), a team's
    members to the organization's owners and the team's members only, 403 to another member of the
    organization (routers/api/v1/permissions/req_team_membership.go), and 403 to everyone else or to a
    token without `read:organization`."""

    def setUp(self):
        from tauceti_tools.forge import ForgeError

        self.ForgeError = ForgeError
        self.asked, self.members, self.refusal = [], ["Alice-Native", "bob"], None
        self.role = "member"  # of the team; or "owner" (of the organization), "organization", "outsider"
        self.teams = [{"id": 4, "name": "reviewers"}, {"id": 5, "name": "reviewers-emeriti"}]
        budget = tempfile.TemporaryDirectory()  # the host's record of unanswered listings, this test's own
        self.addCleanup(budget.cleanup)
        api = SimpleNamespace(request=self.request, collection=self.collection)
        self.source = SimpleNamespace(
            direct_source=True,
            api=api,
            cache_namespace="fixture",
            repository=SimpleNamespace(forge=SimpleNamespace(url="https://forge.test")),
            authenticated_actor=lambda: SimpleNamespace(login="alice-native"),
        )
        self.logged = []
        patches = [
            mock.patch.dict(
                os.environ,
                {"TAUCETI_SCOREBOARD_SIGNERS": "@TauCetiProject/reviewers", "TAUCETI_BUDGET_DIR": budget.name},
            ),
            mock.patch.dict(github._NATIVE_SIGNERS, clear=True),
            mock.patch.object(github, "log", self.logged.append),
            # Any GitHub account on the host is beside the point.
            mock.patch.object(github, "_github_me", mock.Mock(side_effect=AssertionError("asked GitHub"))),
            mock.patch.object(github, "gh_run", mock.Mock(side_effect=AssertionError("asked GitHub"))),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def request(self, method, path):
        raise AssertionError(f"the team is found in the organization's list, not by {path}")

    def collection(self, path):
        self.asked.append(path)
        if self.refusal:
            raise self.ForgeError("refused", status=self.refusal)
        if path == "orgs/TauCetiProject/teams":
            if self.role == "outsider":
                raise self.ForgeError("Must be an organization member", status=403)
            return self.teams
        if self.role == "organization":
            raise self.ForgeError("Must be a team member", status=403)
        return [{"login": login} for login in self.members]

    def until(self):
        return github._NATIVE_SIGNERS[("fixture", "@TauCetiProject/reviewers")][0]

    def recorded(self):
        return list(Path(os.environ["TAUCETI_BUDGET_DIR"]).rglob("*.json"))

    def test_the_native_account_is_checked_against_the_native_team(self):
        self.assertTrue(want(["review"], "review", self.source))
        self.assertEqual(self.asked, ["orgs/TauCetiProject/teams", "teams/4/members"])
        self.assertEqual(github.signer_logins(self.source), {"alice-native", "bob"})  # and no App
        self.assertEqual(len(self.asked), 2)  # one listing serves both

    def test_an_account_the_team_does_not_list_or_admit_skips_review(self):
        self.members = ["bob"]
        self.assertFalse(want([], "review", self.source))
        github._NATIVE_SIGNERS.clear()
        self.refusal = 403  # e.g. a token without read:organization
        self.assertIs(github.scoreboard_membership(self.source), False)
        self.assertIsNone(github.signer_logins(self.source))  # every board stays readable
        self.assertIn("alice-native is not a member", self.logged[0])
        self.assertIn("alice-native may not list", self.logged[1])
        self.assertIn("lacks the read:organization scope", self.logged[1])  # the other cause, named

    def test_an_owner_outside_the_team_lists_it_and_is_not_a_member(self):
        self.role, self.members = "owner", ["bob"]
        self.assertIs(github.scoreboard_membership(self.source), False)
        self.assertEqual(github.signer_logins(self.source), {"bob"})
        self.assertIn("alice-native is not a member of @TauCetiProject/reviewers", self.logged[0])
        self.assertEqual(self.recorded(), [])  # an answer, not a refusal: nothing to back off from

    def test_a_refused_listing_is_no_review_and_is_asked_again_with_a_growing_wait(self):
        self.role = "organization"  # in the organization, not on the team: its members are refused
        with mock.patch.object(github.time, "time", lambda: self.now):
            self.now = 1000.0
            self.assertIs(github.scoreboard_membership(self.source), False)
            self.assertFalse(want([], "review", self.source))
            self.assertFalse(want(["review"], "review", self.source))
            self.assertIsNone(github.signer_logins(self.source))
            self.assertEqual(self.asked, ["orgs/TauCetiProject/teams", "teams/4/members"])
            self.assertIn("may not list @TauCetiProject/reviewers there (HTTP 403)", self.logged[0])
            self.assertIn("only to them and the organization's owners", self.logged[0])
            self.assertNotIn("for now", " ".join(self.logged))  # not reported as an outage
            first = github.BACKOFF_BASE * 2
            self.assertEqual(self.until(), self.now + first)
            # The wait is the host's: a later round (a new process) does not ask before it ends.
            github._NATIVE_SIGNERS.clear()
            self.now = 1000.0 + first - 1
            self.assertIs(github.scoreboard_membership(self.source), False)
            self.assertEqual(len(self.asked), 2)
            github._NATIVE_SIGNERS.clear()
            self.now = 1000.0 + first
            self.assertIs(github.scoreboard_membership(self.source), False)
            self.assertEqual(len(self.asked), 4)
            self.assertEqual(self.until(), self.now + 2 * first)
            for _ in range(6):  # doubling, up to the loop's cap
                self.now = self.until()
                github._NATIVE_SIGNERS.clear()
                github.scoreboard_membership(self.source)
            self.assertEqual(self.until() - self.now, github.BACKOFF_MAX)
            # Added to the team: the next listing reviews, and forgets the wait.
            self.role, self.now = "member", self.until()
            github._NATIVE_SIGNERS.clear()
            self.assertIs(github.scoreboard_membership(self.source), True)
            self.assertEqual(self.recorded(), [])

    def test_a_team_the_organization_does_not_list_is_unseen_and_backs_off(self):
        for members, expected in ((["Alice-Native"], True), (["bob"], False)):
            with self.subTest(members=members), mock.patch.object(github.time, "time", lambda: self.now):
                self.teams, self.members, self.now = [{"id": 5, "name": "reviewers-emeriti"}], members, 1000.0
                github._NATIVE_SIGNERS.clear()
                self.assertIs(github.scoreboard_membership(self.source), github.UNSEEN)
                self.assertFalse(want([], "review", self.source))
                self.assertIn(
                    "cannot see @TauCetiProject/reviewers there: TauCetiProject lists no team", self.logged[-1]
                )
                self.assertEqual(self.until(), self.now + github.BACKOFF_BASE * 2)
                github._NATIVE_SIGNERS.clear()  # a later round within the wait asks nothing
                asked = len(self.asked)
                self.assertIs(github.scoreboard_membership(self.source), github.UNSEEN)
                self.assertEqual(len(self.asked), asked)
                self.teams = [{"id": 4, "name": "reviewers"}]  # the team is there again
                self.now += github.BACKOFF_BASE * 2
                github._NATIVE_SIGNERS.clear()
                self.assertIs(github.scoreboard_membership(self.source), expected)
                self.assertEqual(self.recorded(), [])

    def test_an_outage_is_no_answer_and_is_asked_again_after_a_minute(self):
        self.refusal = 503
        with mock.patch.object(github.time, "time", lambda: self.now):
            self.now = 1000.0
            self.assertIsNone(github.scoreboard_membership(self.source))
            self.assertIsNone(github.scoreboard_membership(self.source))
            self.assertEqual(len(self.asked), 1)
            self.assertIn("cannot list @TauCetiProject/reviewers there", self.logged[0])
            self.assertEqual(self.recorded(), [])  # no backoff record: an outage is not an answer
            self.now, self.refusal = 1061.0, None
            self.assertTrue(github.scoreboard_membership(self.source))
        self.assertNotIn("not a member", " ".join(self.logged))

    def test_review_only_preflight_names_an_unseen_team(self):
        from tauceti_worker import cli

        opts = SimpleNamespace(only=["review"], work_model="claude", dry_run=False)
        for answers, expected in (
            ([github.UNSEEN], "not reviewing: cannot see the reviewers team"),
            ([False, github.UNSEEN], "not reviewing: cannot see the reviewers team"),
            ([None, github.UNSEEN], "cannot read whether"),
            ([False], "is not a member of"),
        ):
            with (
                self.subTest(answers=answers),
                mock.patch.object(cli, "_have", lambda tool: True),
                mock.patch.object(cli, "_review_memberships", lambda cfg, answers=answers: list(answers)),
                self.assertRaises(cli.Die) as raised,
            ):
                cli.preflight(SimpleNamespace(), opts)
            self.assertIn(expected, str(raised.exception))

    def test_a_bound_round_asks_its_own_forge(self):
        from tauceti_worker import worker_sources

        marker = worker_sources._selected.set(self.source)
        self.addCleanup(worker_sources._selected.reset, marker)
        self.assertTrue(want([], "review"))
        self.assertEqual(self.asked[0], "orgs/TauCetiProject/teams")

    def test_a_login_list_names_accounts_of_the_forge_it_is_read_on(self):
        with mock.patch.dict(os.environ, {"TAUCETI_SCOREBOARD_SIGNERS": "Alice-Native, bob"}):
            self.assertTrue(github.signs_scoreboards(self.source))
            self.assertEqual(github.signer_logins(self.source), {"alice-native", "bob"})
        self.assertEqual(self.asked, [])

    def test_review_only_preflight_passes_on_any_forge_whose_account_signs(self):
        from tauceti_worker import cli

        with (
            mock.patch.object(github, "scoreboard_membership", lambda source=None: source is self.source),
            mock.patch("tauceti_worker.worker_sources.native_source", lambda cfg: self.source),
        ):
            for forges, expected in (("github", [False]), ("forgejo", [True]), ("both", [False, True])):
                with self.subTest(forges=forges), mock.patch.dict(os.environ, {"TAUCETI_WORKER_FORGES": forges}):
                    self.assertEqual(cli._review_memberships(None), expected)

    def test_a_forgejo_source_that_cannot_be_set_up_leaves_the_github_answer(self):
        from tauceti_worker import cli
        from tauceti_worker.config import Die

        def unusable(cfg):
            raise Die("the Forgejo credential file is readable by others")

        with (
            mock.patch.object(github, "scoreboard_membership", lambda source=None: True),
            mock.patch("tauceti_worker.worker_sources.native_source", unusable),
            mock.patch.dict(os.environ, {"TAUCETI_WORKER_FORGES": "both"}),
        ):
            self.assertEqual(cli._review_memberships(None), [True, None])


class SurveyBoards(unittest.TestCase):
    """A worker that counts signers only settles each board the shared survey reports once per host."""

    HEAD = "a" * 40

    def setUp(self):
        import tempfile

        from tauceti_worker import review_state

        self.review_state = review_state
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.comments, self.reads, self.changed = {}, [], {}
        environment = {
            "TAUCETI_SCOREBOARD_SIGNERS": "reviewer",
            "TAUCETI_GITHUB_SHARED_DIR": str(self.root / "shared"),
            "GH_TOKEN": "fixture",
            "TAUCETI_GITHUB_CACHE_BYPASS": "0",
        }
        patch = mock.patch.dict(os.environ, environment)
        patch.start()
        self.addCleanup(patch.stop)

    def board(self, cid, author, state="green"):
        meta = {"head_sha": self.HEAD, "states": {"reuse": state}, "runs": []}
        body = "<!--tauceti-scoreboard-->\n<!--tauceti-meta:v1 " + json.dumps(meta) + "-->"
        return {"id": cid, "updated_at": f"2026-12-01T00:00:{cid:02d}Z", "body": body, "user": {"login": author}}

    def worker(self, name="one"):
        def issue_comments(pr):
            self.reads.append(pr)
            return self.comments[pr]

        cfg = SimpleNamespace(wid=name, sbcache=self.root / name / "sb", store_dir=self.root / name, state=self.root)
        return self.review_state.ReviewState(cfg, SimpleNamespace(repo="org/repo", issue_comments=issue_comments))

    def survey(self, state, named=False):
        """Seed `state` as the shared survey would: every account's newest board, author unnamed."""
        from tauceti_worker.survey_facts import scoreboard, scoreboard_order, summarize

        rows = []
        for pr, comments in self.comments.items():
            facts = {**summarize(comments, []), "issue_complete": True, "review_complete": True}
            facts.pop("meta_author", None)
            if named and scoreboard(comments) is not None:
                facts["meta_author"] = max(comments, key=scoreboard_order)["user"]["login"]
            rows.append({"pr": {"number": pr}, "review": facts})
        state.observe([SimpleNamespace(number=pr, updated_at=self.changed.get(pr, "t0")) for pr in self.comments])
        state.seed_survey(rows)

    def test_a_board_whose_named_author_signs_needs_no_read(self):
        self.comments = {1: [self.board(1, "Reviewer")], 2: [self.board(1, "outsider")]}
        state = self.worker()
        self.survey(state, named=True)
        self.assertEqual(state.ledger_clean_head(1), self.HEAD)
        self.assertEqual(self.reads, [])
        self.assertEqual(state.gh_meta(2).provenance, "missing")
        self.assertEqual(self.reads, [2])

    def test_an_unnamed_board_is_settled_once_for_every_worker_on_the_host(self):
        self.comments = {
            1: [self.board(1, "reviewer")],
            2: [self.board(1, "outsider")],
            3: [self.board(1, "reviewer", "blocking_request"), self.board(2, "outsider")],
        }
        for name in ("one", "two"):
            state = self.worker(name)
            for _ in range(2):
                self.survey(state)
                self.assertEqual(state.ledger_clean_head(1), self.HEAD)
                self.assertEqual(state.gh_meta(2).provenance, "missing")
                self.assertEqual(state.gh_meta(3).data["states"], {"reuse": "blocking_request"})
        self.assertEqual(sorted(self.reads), [1, 2, 3])
        # A signer's board that reads exactly like the outsider's leaves the facts as they were;
        # the PR's clock is what says to look again. A new signer set is a new question too.
        self.comments[2].append(self.board(2, "reviewer"))
        self.survey(state)
        self.assertEqual(state.gh_meta(2).provenance, "missing")
        self.changed[2] = "t1"
        self.survey(state)
        self.assertEqual(state.ledger_clean_head(2), self.HEAD)
        self.assertEqual(self.reads.count(2), 2)
        with mock.patch.dict(os.environ, {"TAUCETI_SCOREBOARD_SIGNERS": "outsider"}):
            state = self.worker("three")
            self.survey(state)
            self.assertEqual(state.gh_meta(1).provenance, "missing")
        self.assertEqual(self.reads.count(1), 2)

    def test_a_kept_match_ends_when_the_signed_board_is_gone(self):
        import time

        both = [self.board(1, "reviewer"), self.board(2, "outsider")]
        self.comments = {1: list(both)}
        state = self.worker()
        self.survey(state, named=True)  # the facts name the outsider, whose board reads the same
        self.assertEqual(state.ledger_clean_head(1), self.HEAD)
        # Deleted with the PR's clock moved: another worker on the host asks again.
        self.comments[1] = both[1:]
        self.changed[1] = "t1"
        state = self.worker("two")
        self.survey(state, named=True)
        self.assertEqual(state.gh_meta(1).provenance, "missing")
        self.assertNotEqual(state.ledger_clean_head(1), self.HEAD)
        self.assertEqual(self.reads, [1, 1])
        # Deleted with no clock moved: the kept match is asked again once the recheck is due.
        self.comments[1], self.changed[1] = list(both), "t2"
        self.survey(state, named=True)
        self.assertEqual(state.gh_meta(1).provenance, "fresh")
        self.comments[1] = both[1:]
        state = self.worker("three")
        self.survey(state, named=True)
        self.assertEqual(state.gh_meta(1).provenance, "fresh")
        self.assertEqual(self.reads, [1, 1, 1])
        later = time.time() + 2 * self.review_state.SIGNED_BOARD_RECHECK_S + 60
        with mock.patch("time.time", lambda: later):
            state = self.worker("four")
            self.survey(state, named=True)
            self.assertEqual(state.gh_meta(1).provenance, "missing")
        self.assertEqual(self.reads, [1, 1, 1, 1])

    def test_a_pass_reads_a_bounded_number_and_later_passes_catch_up(self):
        self.comments = {pr: [self.board(1, "reviewer")] for pr in range(1, 6)}
        state = self.worker()
        with mock.patch.object(self.review_state, "SIGNED_BOARD_READS_PER_PASS", 2):
            for settled in (2, 4, 5, 5):
                self.survey(state)
                answers = [state.gh_meta(pr).provenance for pr in self.comments]
                self.assertEqual(answers.count("fresh"), settled)
                self.assertEqual(answers.count("deferred"), 5 - settled)
        self.assertEqual(sorted(self.reads), [1, 2, 3, 4, 5])

    def test_a_host_logged_in_through_gh_alone_keeps_answers_and_is_bounded_too(self):
        from tauceti_worker import github_transport

        self.comments = {pr: [self.board(1, "outsider" if pr == 1 else "reviewer")] for pr in range(1, 6)}
        with mock.patch.object(self.review_state, "SIGNED_BOARD_READS_PER_PASS", 2):
            os.environ.pop("GH_TOKEN")  # setUp's patch restores the environment
            os.environ.pop("GITHUB_TOKEN", None)
            self.assertIsNone(github_transport.scope())
            # Each pass is a new worker, as each round of a loop is: only the host's answers carry over.
            for name, deferred in (("one", 3), ("two", 1), ("three", 0), ("four", 0)):
                state = self.worker(name)
                self.survey(state)
                answers = [state.gh_meta(pr).provenance for pr in self.comments]
                self.assertEqual(answers.count("deferred"), deferred)
                self.assertEqual(answers[0], "missing")
        self.assertEqual(sorted(self.reads), [1, 2, 3, 4, 5])
        # A PR that changed is asked again, and only that one.
        self.comments[1].append(self.board(2, "reviewer"))
        self.changed[1] = "t1"
        self.survey(state)
        self.assertEqual(state.ledger_clean_head(1), self.HEAD)
        self.assertEqual(state.gh_meta(2).provenance, "fresh")
        self.assertEqual(self.reads[5:], [1])

    def classify(self, prs, stages, count=0):
        """One survey by a new worker of `prs` ({number: (author, label, build state, day changed)})."""
        import importlib

        from tauceti_worker.survey_facts import CONTRACT, summarize

        survey = importlib.import_module("tauceti_worker.survey")
        rows = []
        for number, (author, label, build, day) in prs.items():
            facts = {**summarize(self.comments[number], []), "issue_complete": True, "review_complete": True}
            facts.pop("meta_author", None)
            pr = {
                "number": number,
                "author": {"login": author},
                "headRefOid": self.HEAD,
                "headRepositoryOwner": {"login": author},
                "labels": [{"name": label}],
                "statusCheckRollup": [{"context": "build", "state": build}],
                "updatedAt": f"2026-12-{day:02d}T00:00:00Z",
            }
            rows.append({"contract": CONTRACT, "pr": pr, "review": facts})
        state = self.worker()
        with (
            mock.patch.object(survey, "me", return_value="worker"),
            mock.patch.object(survey, "can_push", return_value=False),
            mock.patch("tauceti_worker.github_state.read_survey", return_value=(True, rows)),
        ):
            return survey.survey(state.cfg, state.gh, state, SimpleNamespace(read=lambda _: count), stages=stages)

    def test_the_cache_cleanup_reaches_the_answers_of_a_host_logged_in_through_gh_alone(self):
        from tauceti_worker.read_cache import prune_read_cache

        os.environ.pop("GH_TOKEN")  # setUp's patch restores the environment
        os.environ.pop("GITHUB_TOKEN", None)
        self.comments = {pr: [self.board(1, "reviewer")] for pr in range(1, 6)}
        state = self.worker()
        self.survey(state)
        for pr in self.comments:
            state.gh_meta(pr)
        cache = self.root / "shared" / "cache"
        self.assertEqual(len(list(cache.glob("*/*.json"))), 5)
        prune_read_cache(cache, max_files=2)
        self.assertEqual(len(list(cache.glob("*/*.json"))), 2)

    def test_each_token_keeps_its_own_answers(self):
        self.comments = {1: [self.board(1, "reviewer")]}
        for token, reads in (("fixture", 1), ("another", 2), ("fixture", 2)):
            with mock.patch.dict(os.environ, {"GH_TOKEN": token}):
                state = self.worker()
                self.survey(state)
                self.assertEqual(state.gh_meta(1).provenance, "fresh")
            self.assertEqual(len(self.reads), reads)

    def test_a_survey_settles_the_prs_awaiting_review_first_then_new_changes_and_others_in_turn(self):
        prs = {
            1: ("author", "awaiting-author", "SUCCESS", 3),
            2: ("author", "ready-to-merge", "SUCCESS", 2),
            3: ("author", "awaiting-review", "SUCCESS", 4),
            4: ("author", "awaiting-author", "SUCCESS", 1),
            5: ("author", "awaiting-review", "SUCCESS", 5),
        }
        self.comments = {number: [self.board(1, "outsider")] for number in prs}
        drawn = mock.patch("random.sample", lambda rest, count: rest[::-1])  # "random" draws the oldest
        with drawn, mock.patch.object(self.review_state, "SIGNED_BOARD_READS_PER_PASS", 1):
            for _ in prs:
                found = self.classify(prs, ["review"])
        self.assertEqual(self.reads, [3, 5, 1, 4, 2])
        self.assertEqual([c.pr for c in found.reviewable.actionable], [1, 2, 3, 4, 5])
        with drawn:  # every counter at 1,000: review errors are capped
            found = self.classify(prs, ["review"], count=1000)
        self.assertEqual(found.review_capped, [1, 2, 3, 4, 5])

    def test_a_backlog_of_reviews_does_not_keep_the_workers_own_red_pr_from_fix(self):
        prs = {number: ("author", "awaiting-review", "SUCCESS", number) for number in (1, 2, 3)}
        prs[4] = ("worker", "awaiting-author", "FAILURE", 9)
        self.comments = {number: [self.board(1, "reviewer")] for number in prs}
        self.comments[4] = [self.board(1, "reviewer", "blocking_request")]
        with mock.patch.object(self.review_state, "SIGNED_BOARD_READS_PER_PASS", 2):
            found = self.classify(prs, ["review", "fix"])
        self.assertEqual([c.pr for c in found.needs_fix.actionable], [4])
        self.assertEqual(self.reads, [4, 1])

    def test_a_host_that_bypasses_the_cache_is_not_bounded(self):
        self.comments = {pr: [self.board(1, "reviewer")] for pr in (1, 2, 3)}
        state = self.worker()
        with (
            mock.patch.object(self.review_state, "SIGNED_BOARD_READS_PER_PASS", 1),
            mock.patch.dict(os.environ, {"TAUCETI_GITHUB_CACHE_BYPASS": "1"}),
        ):
            self.survey(state)
            self.assertEqual([state.gh_meta(pr).provenance for pr in self.comments], ["fresh"] * 3)

    def test_an_unreadable_pr_is_a_failed_read_and_is_asked_again(self):
        self.comments = {1: None}
        rows = [{"pr": {"number": 1}, "review": {"meta": {"head_sha": self.HEAD}, "issue_complete": True}}]
        for name in ("one", "two"):
            state = self.worker(name)
            state.seed_survey(rows)
            self.assertEqual(state.gh_meta(1).provenance, "fetch_failed")
        self.assertEqual(self.reads, [1, 1])


if __name__ == "__main__":
    unittest.main()
