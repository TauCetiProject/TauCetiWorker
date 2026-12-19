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

    def test_a_failed_listing_counts_every_board_until_the_rule_begins_then_defers(self):
        clock = Clock()

        def down():
            raise RuntimeError("HTTP 404")

        signers = Signers(down, label="t", extra={"since:2000"}, clock=clock)
        before = signers.current()
        comments = [{"body": BOARD, "author": "mallory"}]  # no `updated_at`: counted all the same
        self.assertEqual(signed_comments(comments, before), comments)
        name = signers.digest()
        self.assertTrue(signers.listed() and signers.stands(name))
        self.assertTrue(signers.status()["fallback"])
        clock.now = 2000.0  # the rule begins: an approval made under the fallback stands no more
        self.assertFalse(signers.listed() or signers.stands(name))
        with self.assertRaises(RequestDeferred):
            signers.current()
        self.assertFalse(signers.status()["fallback"])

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
            if path == "user":
                return {"id": 9, "login": "tauceti-queue"}
            if path.startswith("orgs/"):
                teams = [{"id": 5, "name": "reviewers"}, {"id": 6, "name": "reviewers-old"}]
                return teams if path.endswith("page=1") else []
            return [{"login": "Alice"}] if path.endswith("page=1") else []

        signers = forgejo_signers("@TauCetiProject/reviewers", types.SimpleNamespace(request=request))
        self.assertEqual(signers.current(), {"alice"})
        self.assertEqual(
            requests[:2], ["orgs/TauCetiProject/teams?limit=50&page=1", "orgs/TauCetiProject/teams?limit=50&page=2"]
        )
        self.assertTrue(requests[2].startswith("teams/5/members?"))
        missing = forgejo_signers("@TauCetiProject/nobody", types.SimpleNamespace(request=request))
        with self.assertRaisesRegex(RequestDeferred, "no single Forgejo team TauCetiProject/nobody"):
            missing.current()


class ForgejoRoleTests(unittest.TestCase):
    """Which source accounts can list the Forgejo team, answered as Forgejo 17.0.2 answers an account
    that is not a site administrator: the organization's team list to any member of the organization
    (routers/api/v1/api.go, `orgs/{org}/teams`), a team's members to the organization's owners and the
    team's own members only, 403 to another member of the organization
    (routers/api/v1/permissions/req_team_membership.go L21-L38), and a team search filtered to the
    caller's own teams, owners included (routers/api/v1/org/team.go L795-L798)."""

    def setUp(self):
        from tauceti_tools.forge import ForgeError

        self.ForgeError = ForgeError
        self.role = (
            "owner"  # of the organization, outside the team; or "member" (of the team), "organization", "outsider"
        )
        self.teams = [{"id": 5, "name": "reviewers"}, {"id": 6, "name": "owners"}]
        self.members = [{"id": 11, "login": "Alice"}, {"id": 12, "login": "bob"}]
        self.me = {"id": 9, "login": "tauceti-queue"}
        self.clock = Clock()
        self.signers = forgejo_signers(
            "@TauCetiProject/reviewers", types.SimpleNamespace(request=self.request), clock=self.clock
        )

    def request(self, method, path):
        if path == "user":
            return self.me
        page = 1 if path.endswith("page=1") else 2
        if path.startswith("orgs/TauCetiProject/teams/search"):
            mine = [5] if self.role == "member" else []
            return {"ok": True, "data": [t for t in self.teams if t["id"] in mine]}
        if path.startswith("orgs/TauCetiProject/teams?"):
            if self.role == "outsider":
                raise self.ForgeError("Must be an organization member", status=403)
            return self.teams if page == 1 else []
        if path.startswith("teams/5/members?"):
            if self.role in ("organization", "outsider"):
                raise self.ForgeError("Must be a team member", status=403)
            members = self.members + ([self.me] if self.role == "member" else [])
            return members if page == 1 else []
        raise AssertionError(path)

    def test_an_owner_outside_the_team_lists_its_members(self):
        # The team search shows this owner no team: the queue no longer depends on it.
        self.assertEqual(self.request("GET", "orgs/TauCetiProject/teams/search?q=reviewers")["data"], [])
        self.assertEqual(self.signers.current(), {"alice", "bob"})
        self.assertEqual(self.signers.status()["error"], None)

    def test_the_queues_own_account_on_the_team_never_signs(self):
        self.role = "member"
        self.assertEqual(self.signers.current(), {"alice", "bob"})
        comments = [{"body": BOARD, "user": {"login": "tauceti-queue"}}, {"body": BOARD, "user": {"login": "bob"}}]
        self.assertEqual([c["user"]["login"] for c in signed_comments(comments, self.signers.current())], ["bob"])
        # Matched by ID, so a renamed account is still dropped; by login where a row has no ID.
        self.me, self.clock.now = {"id": 9, "login": "renamed-queue"}, self.clock.now + 601
        self.members = [{"id": 11, "login": "Alice"}]
        self.assertEqual(self.signers.current(), {"alice"})
        self.members, self.me = [{"login": "Tauceti-Queue"}, {"login": "bob"}], {"login": "tauceti-queue"}
        self.clock.now += 601
        self.assertEqual(self.signers.current(), {"bob"})
        # The account alone on the team is a team that names nobody: nothing is decided by it.
        self.members, self.clock.now = [], self.clock.now + 3601
        with self.assertRaises(RequestDeferred):
            self.signers.current()

    def test_a_source_with_neither_role_waits_and_says_which_role_it_lacks(self):
        for role, lacks in (
            ("organization", "make the account an owner of the organization or a member of the team"),
            ("outsider", "it must be in that organization, and its token needs read:organization"),
        ):
            with self.subTest(role=role):
                self.role, self.clock.now = role, self.clock.now + 3601
                signers = forgejo_signers(
                    "@TauCetiProject/reviewers", types.SimpleNamespace(request=self.request), clock=self.clock
                )
                self.assertFalse(signers.status()["listed"])
                with (
                    self.assertLogs("tauceti_queue.signers", "WARNING") as logged,
                    self.assertRaises(RequestDeferred) as deferred,
                ):
                    signers.current()
                self.assertIn("HTTP 403", str(deferred.exception))
                self.assertIn(lacks, str(deferred.exception))
                self.assertIn(lacks, logged.output[0])
                status = signers.status()
                self.assertEqual((status["listed"], status["listed_at"]), (False, None))
                self.assertIn(lacks, status["error"])
                # The same cause a minute later is not logged again; the PRs still wait.
                self.clock.now += 61
                with self.assertNoLogs("tauceti_queue.signers", "WARNING"), self.assertRaises(RequestDeferred):
                    signers.current()
                self.role, self.clock.now = "owner", self.clock.now + 61
                with self.assertLogs("tauceti_queue.signers", "INFO") as logged:
                    self.assertEqual(signers.current(), {"alice", "bob"})
                self.assertIn("listed again", logged.output[-1])
                self.assertEqual(
                    signers.status(),
                    {
                        "label": "forgejo:@TauCetiProject/reviewers",
                        "listed": True,
                        "listed_at": self.clock.now,
                        "error": None,
                        "fallback": False,
                        "starts_at": None,
                    },
                )

    def test_an_outage_is_not_reported_as_a_role(self):
        def request(method, path):
            raise self.ForgeError("Forgejo unavailable", status=503)

        signers = forgejo_signers("@TauCetiProject/reviewers", types.SimpleNamespace(request=request), clock=self.clock)
        with self.assertRaises(RequestDeferred) as deferred:
            signers.current()
        self.assertIn("Forgejo unavailable", str(deferred.exception))
        self.assertNotIn("owner", str(deferred.exception))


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
