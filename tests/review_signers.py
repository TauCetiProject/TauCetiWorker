"""Only a scoreboard signer's worker runs the Review phase; everyone else's leaves it out."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import os
import subprocess
import sys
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
                self.assertEqual(github.signer_spec(), "@TauCetiProject/reviewers")

    def test_the_wildcard_restricts_nobody(self):
        self.spec("*")
        self.assertIsNone(github.signer_spec())
        self.assertTrue(want([], "review"))
        self.assertEqual(self.calls, [])

    def test_an_empty_setting_is_the_project_default(self):
        self.spec("")
        with mock.patch("tauceti_tools.project.active", lambda: None):
            self.assertEqual(github.signer_spec(), "@TauCetiProject/reviewers")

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
    """On Forgejo the account, the team and the listing are that forge's own."""

    def setUp(self):
        from tauceti_tools.forge import ForgeError

        self.ForgeError = ForgeError
        self.asked, self.members, self.refusal = [], ["Alice-Native", "bob"], None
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
            mock.patch.dict(os.environ, {"TAUCETI_SCOREBOARD_SIGNERS": "@TauCetiProject/reviewers"}),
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
        self.asked.append(path)
        if self.refusal:
            raise self.ForgeError("refused", status=self.refusal)
        return {"data": [{"id": 4, "name": "reviewers"}, {"id": 5, "name": "reviewers-emeriti"}]}

    def collection(self, path):
        self.asked.append(path)
        return [{"login": login} for login in self.members]

    def test_the_native_account_is_checked_against_the_native_team(self):
        self.assertTrue(want(["review"], "review", self.source))
        self.assertEqual(self.asked, ["orgs/TauCetiProject/teams/search?q=reviewers", "teams/4/members"])
        self.assertEqual(github.signer_logins(self.source), {"alice-native", "bob"})  # and no App
        self.assertEqual(len(self.asked), 2)  # one listing serves both

    def test_an_account_the_team_does_not_list_or_admit_skips_review(self):
        self.members = ["bob"]
        self.assertFalse(want([], "review", self.source))
        github._NATIVE_SIGNERS.clear()
        self.refusal = 403
        self.assertIs(github.scoreboard_membership(self.source), False)
        self.assertIsNone(github.signer_logins(self.source))  # every board stays readable
        self.assertIn("alice-native is not a member", self.logged[0])
        self.assertIn("alice-native may not list", self.logged[1])

    def test_an_outage_is_no_answer_and_is_asked_again_after_a_minute(self):
        self.refusal = 503
        with mock.patch.object(github.time, "time", lambda: self.now):
            self.now = 1000.0
            self.assertIsNone(github.scoreboard_membership(self.source))
            self.assertIsNone(github.scoreboard_membership(self.source))
            self.assertEqual(len(self.asked), 1)
            self.now, self.refusal = 1061.0, None
            self.assertTrue(github.scoreboard_membership(self.source))
        self.assertNotIn("not a member", " ".join(self.logged))

    def test_a_bound_round_asks_its_own_forge(self):
        from tauceti_worker import worker_sources

        marker = worker_sources._selected.set(self.source)
        self.addCleanup(worker_sources._selected.reset, marker)
        self.assertTrue(want([], "review"))
        self.assertEqual(self.asked[0], "orgs/TauCetiProject/teams/search?q=reviewers")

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


if __name__ == "__main__":
    unittest.main()
