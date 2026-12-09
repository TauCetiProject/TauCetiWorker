"""Signer listings: parsing, caching, deferral on failure, and the Forgejo team mirror."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tauceti_queue import forgejo_team_sync
from tauceti_queue.github_adapter import RequestDeferred
from tauceti_queue.signers import (
    GITHUB_APP_SIGNERS,
    Signers,
    forgejo_signers,
    github_signers,
    parse_spec,
    signed_comments,
)

BOARD = "<!--tauceti-scoreboard-->\n<!--tauceti-meta:v1 {}-->"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class SignerTests(unittest.TestCase):
    def test_specs(self):
        self.assertEqual(parse_spec("@TauCetiProject/reviewers"), ("team", "TauCetiProject", "reviewers"))
        self.assertEqual(parse_spec(" alice, bob "), ("logins", ("alice", "bob")))
        for spec in ("", "@reviewers", "@a/b/c", "alice; bob", ","):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                parse_spec(spec)

    def test_only_signer_boards_survive(self):
        comments = [
            {"body": BOARD, "user": {"login": "Alice"}},
            {"body": BOARD, "user": {"login": "mallory"}},
            {"body": BOARD, "author": "bob"},
            {"body": "ordinary", "user": {"login": "mallory"}},
        ]
        kept = signed_comments(comments, frozenset({"alice", "bob"}))
        self.assertEqual([c.get("author") or c["user"]["login"] for c in kept], ["Alice", "bob", "mallory"])
        self.assertIs(signed_comments(comments, None), comments)
        self.assertIsInstance(signed_comments(tuple(comments), frozenset()), tuple)

    def test_a_since_clause_keeps_the_boards_that_stood_when_the_rule_began(self):
        spec = "alice since 2026-12-01T00:00:00Z"  # 1796083200
        self.assertEqual(parse_spec(spec), ("logins", ("alice",)))
        self.assertEqual(parse_spec("@Org/team  since  2026-12-01T01:00:00+01:00"), ("team", "Org", "team"))
        for bad in ("alice since 2026-12-01T00:00:00", "alice since noon", "since 2026-12-01T00:00:00Z"):
            with self.subTest(spec=bad), self.assertRaises(ValueError):
                parse_spec(bad)
        github, forgejo = github_signers(spec, None), forgejo_signers(spec, None)
        self.assertEqual(github.current(), {"alice", "since:1796083200"} | GITHUB_APP_SIGNERS)
        self.assertEqual(forgejo.current(), {"alice", "since:1796083200"})
        self.assertNotEqual(github.digest(), github_signers("alice", None).digest())
        comments = [
            {"body": BOARD, "author": "mallory", "updated_at": "2026-11-30T23:59:59Z"},
            {"body": BOARD, "author": "mallory", "updated_at": "2026-12-01T00:59:59+01:00"},
            {"body": BOARD, "author": "mallory", "updated_at": "2026-12-01T00:00:00Z"},
            {"body": BOARD, "author": "mallory", "updated_at": "2026-11-30T23:59:59"},
            {"body": BOARD, "author": "mallory", "created_at": "2026-11-30T23:59:59Z"},
            {"body": BOARD, "author": "alice", "updated_at": "2026-12-02T00:00:00Z"},
        ]
        kept = signed_comments(comments, forgejo.current())
        self.assertEqual([comments.index(c) for c in kept], [0, 1, 5])

    def test_listing_is_cached_refreshed_and_kept_through_a_short_outage(self):
        clock, calls, answer = Clock(), [], [["Alice"]]

        def fetch():
            calls.append(clock.now)
            if isinstance(answer[0], Exception):
                raise answer[0]
            return answer[0]

        signers = Signers(fetch, label="t", clock=clock, refresh_seconds=600, max_stale_seconds=3600)
        first = signers.digest()  # lists the team, so the policy revision names it from the start
        self.assertEqual(signers.current(), {"alice"})
        self.assertEqual(signers.digest(), first)
        # A restart builds a new listing; the same members must give the same name.
        self.assertEqual(Signers(lambda: ["ALICE"], label="t", clock=clock).digest(), first)
        clock.now += 300
        signers.current()
        self.assertEqual(len(calls), 1)
        clock.now += 400
        answer[0] = RuntimeError("down")
        self.assertEqual(signers.current(), {"alice"})  # stale but within max_stale
        clock.now += 30
        signers.current()
        self.assertEqual(len(calls), 2)  # no retry within a minute
        clock.now += 3600
        with self.assertRaises(RequestDeferred) as raised:
            signers.current()
        self.assertEqual(raised.exception.resource, "signers")
        self.assertEqual(signers.digest(), first)  # unlistable: still named by its last listing
        self.assertEqual(len(calls), 3)
        answer[0] = ["alice", "Carol"]
        clock.now += 61
        self.assertNotEqual(signers.digest(), first)  # refreshed without any evaluation asking
        self.assertEqual(signers.current(), {"alice", "carol"})
        self.assertEqual(len(calls), 4)

    def test_an_unlistable_team_is_asked_once_a_minute(self):
        clock, calls = Clock(), []

        def down():
            calls.append(clock.now)
            raise RuntimeError("403")

        signers = Signers(down, label="t", clock=clock)
        for _ in range(5):
            with self.assertRaises(RequestDeferred) as raised:
                signers.current()
            clock.now += 1
        self.assertEqual(len(calls), 1)
        self.assertIn("403", str(raised.exception))
        self.assertEqual(raised.exception.retry_at, 1060.0)
        clock.now += 60
        with self.assertRaises(RequestDeferred):
            signers.current()
        self.assertEqual(len(calls), 2)

    def test_a_first_failure_or_an_empty_team_defers(self):
        for fetch in (lambda: [], lambda: (_ for _ in ()).throw(RuntimeError("404"))):
            with self.subTest(fetch=fetch), self.assertRaises(RequestDeferred):
                Signers(fetch, label="t").current()

    def test_unchecked_signs_everyone(self):
        self.assertIsNone(Signers.unchecked().current())
        self.assertEqual(Signers.unchecked().digest(), "unchecked")

    def test_github_team_listing_adds_the_review_apps(self):
        client = types.SimpleNamespace(paginate=lambda path: [{"login": "Alice"}] if path.endswith("/members") else [])
        signers = github_signers("@TauCetiProject/reviewers", client)
        self.assertEqual(signers.current(), {"alice"} | GITHUB_APP_SIGNERS)
        self.assertIn("tauceti-review-poster[bot]", signers.current())
        self.assertEqual(github_signers("x", client).current(), {"x"} | GITHUB_APP_SIGNERS)

    def test_forgejo_team_listing_has_no_github_apps(self):
        requests = []

        def request(method, path):
            requests.append(path)
            if path.startswith("orgs/"):
                return {"ok": True, "data": [{"id": 5, "name": "reviewers"}, {"id": 6, "name": "reviewers-old"}]}
            if path == "user":
                return {"id": 9, "login": "tauceti-queue"}
            return [{"login": "Alice"}] if path.endswith("page=1") else []

        signers = forgejo_signers("@TauCetiProject/reviewers", types.SimpleNamespace(request=request))
        self.assertEqual(signers.current(), {"alice"})
        self.assertEqual(requests[0], "orgs/TauCetiProject/teams/search?q=reviewers")
        self.assertTrue(requests[1].startswith("teams/5/members?"))
        missing = forgejo_signers("@TauCetiProject/nobody", types.SimpleNamespace(request=lambda m, p: {"data": []}))
        with self.assertRaises(RequestDeferred):
            missing.current()


class ForgejoVisibilityTests(unittest.TestCase):
    """Forgejo shows a team, and lists its members, to the queue's account only while that account is
    on it (routers/api/v1/org/team.go `SearchTeam`, permissions/req_team_membership.go)."""

    def setUp(self):
        self.teams = [{"id": 5, "name": "reviewers"}]
        self.members = [{"id": 9, "login": "tauceti-queue"}, {"id": 11, "login": "Alice"}, {"id": 12, "login": "bob"}]
        self.me = {"id": 9, "login": "tauceti-queue"}

    def request(self, method, path):
        if path.startswith("orgs/"):
            return {"ok": True, "data": self.teams}
        if path == "user":
            return self.me
        return self.members if path.endswith("page=1") else []

    def test_the_queues_own_account_is_on_the_team_but_never_signs(self):
        clock = Clock()
        signers = forgejo_signers("@TauCetiProject/reviewers", types.SimpleNamespace(request=self.request), clock=clock)
        self.assertEqual(signers.current(), {"alice", "bob"})
        comments = [{"body": BOARD, "user": {"login": "tauceti-queue"}}, {"body": BOARD, "user": {"login": "bob"}}]
        self.assertEqual([c["user"]["login"] for c in signed_comments(comments, signers.current())], ["bob"])
        # Matched by ID, so a renamed account is still dropped; by login when a row has no ID.
        self.me, clock.now = {"id": 9, "login": "renamed-queue"}, clock.now + 601
        self.assertEqual(signers.current(), {"alice", "bob"})
        self.members, self.me, clock.now = (
            [{"login": "Tauceti-Queue"}, {"login": "bob"}],
            {"login": "tauceti-queue"},
            clock.now + 601,
        )
        self.assertEqual(signers.current(), {"bob"})
        # The account alone on the team is a team that names nobody: nothing is decided by it.
        self.members, clock.now = [{"id": 9, "login": "tauceti-queue"}], clock.now + 3601
        with self.assertRaises(RequestDeferred):
            signers.current()

    def test_an_unseen_team_defers_with_its_cause_in_the_status_and_the_log(self):
        clock = Clock()
        self.teams = []  # the queue's account is not on the team
        signers = forgejo_signers("@TauCetiProject/reviewers", types.SimpleNamespace(request=self.request), clock=clock)
        self.assertEqual(signers.status()["listed"], False)
        with (
            self.assertLogs("tauceti_queue.signers", "WARNING") as logged,
            self.assertRaises(RequestDeferred) as deferred,
        ):
            signers.current()
        self.assertIn("cannot see team TauCetiProject/reviewers", str(deferred.exception))
        self.assertIn("must be a member of reviewers", logged.output[0])
        status = signers.status()
        self.assertEqual((status["listed"], status["listed_at"]), (False, None))
        self.assertIn("cannot see team", status["error"])
        # The same cause a minute later is not logged again; the PRs still wait.
        clock.now += 61
        with self.assertNoLogs("tauceti_queue.signers", "WARNING"), self.assertRaises(RequestDeferred):
            signers.current()
        self.teams, clock.now = [{"id": 5, "name": "reviewers"}], clock.now + 61
        with self.assertLogs("tauceti_queue.signers", "INFO") as logged:
            self.assertEqual(signers.current(), {"alice", "bob"})
        self.assertIn("listed again", logged.output[-1])
        self.assertEqual(
            signers.status(),
            {"label": "forgejo:@TauCetiProject/reviewers", "listed": True, "listed_at": clock.now, "error": None},
        )


class TeamMirrorTests(unittest.TestCase):
    def test_a_github_team_is_mirrored_by_github_id(self):
        calls = []

        def get(method, url, token, scheme="token"):
            calls.append((method, url))
            if "api.github.com/orgs/TauCetiProject/teams/reviewers/members" in url:
                return [{"id": 11}, {"id": 12}], ""
            if "/orgs/TauCetiProject/teams" in url:
                return ([{"id": 3, "name": "reviewers"}] if "page=1" in url else []), ""
            if "/admin/users" in url:
                users = [
                    {"login": "alice", "login_name": "11", "source_id": 1},
                    {"login": "bob", "login_name": "13", "source_id": 1},
                    {"login": "carol", "login_name": "12", "source_id": 2},
                ]
                return (users if "page=1" in url else []), ""
            if "/teams/3/members" in url and method == "GET":
                return ([{"login": "bob"}] if "page=1" in url else []), ""
            return None, ""

        args = types.SimpleNamespace(
            github_team="TauCetiProject/reviewers",
            github_repository=None,
            github_token="g",
            forgejo_url="https://forge.example",
            forgejo_token="f",
            org="TauCetiProject",
            team="reviewers",
            github_source_id=1,
            dry_run=False,
        )
        forgejo_team_sync.sync(args, get=get)
        writes = [(m, u.rsplit("/", 1)[-1]) for m, u in calls if m != "GET"]
        self.assertEqual(writes, [("PUT", "alice"), ("DELETE", "bob")])
        # The configuration writes the team as `@org/slug`; the flag takes either form.
        self.assertEqual(forgejo_team_sync.github_team_member_ids("@TauCetiProject/reviewers", "g", get), {11, 12})

    def test_a_kept_account_is_neither_removed_nor_added(self):
        calls = []

        def get(method, url, token, scheme="token"):
            calls.append((method, url))
            if "api.github.com" in url:
                return [{"id": 11}], ""
            if "/orgs/TauCetiProject/teams" in url:
                return ([{"id": 3, "name": "reviewers"}] if "page=1" in url else []), ""
            if "/admin/users" in url:
                users = [
                    {"login": "alice", "login_name": "11", "source_id": 1},
                    {"login": "tauceti-queue", "login_name": "", "source_id": 0},
                ]
                return (users if "page=1" in url else []), ""
            if "/teams/3/members" in url and method == "GET":
                return ([{"login": "Tauceti-Queue"}, {"login": "mallory"}] if "page=1" in url else []), ""
            return None, ""

        args = types.SimpleNamespace(
            github_team="TauCetiProject/reviewers",
            github_repository=None,
            github_token="g",
            forgejo_url="https://forge.example",
            forgejo_token="f",
            org="TauCetiProject",
            team="reviewers",
            github_source_id=1,
            dry_run=False,
            keep=["tauceti-queue"],
        )
        forgejo_team_sync.sync(args, get=get)
        writes = [(m, u.rsplit("/", 1)[-1]) for m, u in calls if m != "GET"]
        self.assertEqual(writes, [("PUT", "alice"), ("DELETE", "mallory")])
        self.assertEqual(
            forgejo_team_sync.plan([{"login": "alice", "login_name": "11", "source_id": 1}], [], {11}, 1, ["ALICE"]),
            ([], [], []),
        )

    def test_a_team_github_lists_as_empty_empties_the_mirror(self):
        calls, github = [], [[]]

        def get(method, url, token, scheme="token"):
            calls.append((method, url))
            if "api.github.com" in url:
                if isinstance(github[0], Exception):
                    raise github[0]
                return github[0], ""
            if "/orgs/TauCetiProject/teams" in url:
                return ([{"id": 3, "name": "reviewers"}] if "page=1" in url else []), ""
            if "/admin/users" in url:
                return ([{"login": "bob", "login_name": "13", "source_id": 1}] if "page=1" in url else []), ""
            if "/teams/3/members" in url and method == "GET":
                return ([{"login": "bob"}] if "page=1" in url else []), ""
            return None, ""

        args = types.SimpleNamespace(
            github_team="TauCetiProject/reviewers",
            github_repository=None,
            github_token="g",
            forgejo_url="https://forge.example",
            forgejo_token="f",
            org="TauCetiProject",
            team="reviewers",
            github_source_id=1,
            dry_run=False,
        )
        forgejo_team_sync.sync(args, get=get)
        self.assertEqual([(m, u.rsplit("/", 1)[-1]) for m, u in calls if m != "GET"], [("DELETE", "bob")])
        # A listing that fails is no answer, and removes nobody.
        calls.clear()
        github[0] = OSError("unavailable")
        with self.assertRaises(OSError):
            forgejo_team_sync.sync(args, get=get)
        self.assertEqual([m for m, _ in calls if m != "GET"], [])


if __name__ == "__main__":
    unittest.main()
