#!/usr/bin/env python3
"""The Forgejo claims-writers team gives every allowed account code write on the lease repository only."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import tauceti_queue.forgejo_claims_access as module
from tauceti_queue.forgejo_claims_access import Refused, main, parse_removed, plan, sync

BASE = "https://forge.example/api/v1"
CLAIMS = {"full_name": "TauCetiProject/tauceti-claims", "has_actions": False}
TAUCETI = {"full_name": "TauCetiProject/TauCeti", "has_actions": True}


def team(**overrides):
    return {
        "id": 3,
        "name": "claims-writers",
        "includes_all_repositories": False,
        "can_create_org_repo": False,
        "permission": "write",
        "units_map": {"repo.code": "write"},
    } | overrides


class Fake:
    def __init__(self, users, members, teams=None, team_repos=None, org_repos=None):
        self.users, self.members = users, members
        self.teams = [{"id": 2, "name": "contributor-fleets"}, team()] if teams is None else teams
        self.team_repos = [CLAIMS] if team_repos is None else team_repos
        self.org_repos = [TAUCETI, CLAIMS] if org_repos is None else org_repos
        self.writes = []

    def __call__(self, method, url, token, scheme="token", body=None):
        assert token == "fj" and scheme == "token"
        if method != "GET":
            self.writes.append((method, url) + ((body,) if body is not None else ()))
            if method == "POST":
                created = team(id=9)
                self.teams.append(created)
                self.team_repos = []
                return created, ""
            return None, ""
        page = int(url.rsplit("page=", 1)[1])
        path = url[len(BASE) + 1 :].split("?")[0]
        rows = {
            "orgs/TauCetiProject/teams": self.teams,
            "orgs/TauCetiProject/repos": self.org_repos,
            "admin/users": self.users,
            "teams/3/members": self.members,
            "teams/3/repos": self.team_repos,
            "teams/9/members": [],
            "teams/9/repos": self.team_repos,
        }[path]
        return rows[(page - 1) * 50 : page * 50], ""


def user(login, uid, github_id=None, prohibit_login=False):
    return {
        "id": uid,
        "login": login,
        "source_id": 1 if github_id else 0,
        "login_name": str(github_id or ""),
        "prohibit_login": prohibit_login,
    }


FILLERS = [user(f"filler{i}", 1000 + i) for i in range(60)]
FLEET = user("tauceti-ai-for-science", 5, github_id=99)


class Workspace:
    def __init__(self, test, removed=None, landers=None):
        directory = tempfile.TemporaryDirectory()
        test.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.removed = self.root / "removed.txt"
        self.landers = self.root / "landers.json"
        if removed is not None:
            self.removed.write_text(removed)
        if landers is not None:
            self.landers.write_text(
                json.dumps(
                    {
                        "schema": "tauceti-queue.claims-forgejo-landers/v1",
                        "landers": [{"forgejo_pr": 10 + i, "github_id": g} for i, g in enumerate(landers)],
                    }
                )
            )


def args(workspace, rule="all-users", dry_run=False, fleet=("tauceti-ai-for-science",)):
    return SimpleNamespace(
        forgejo_url="https://forge.example/",
        forgejo_token="fj",
        org="TauCetiProject",
        repository="tauceti-claims",
        team="claims-writers",
        rule=rule,
        fleet_account=list(fleet),
        removed_file=workspace.removed,
        landers_file=workspace.landers,
        github_source_id=1,
        github_user=None,
        github_repository="TauCetiProject/tauceti-claims",
        github_token=None,
        dry_run=dry_run,
    )


def quietly(function, *arguments):
    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):
        function(*arguments)
    return stderr.getvalue()


class RemovedList(unittest.TestCase):
    def test_logins_ids_comments_and_blank_lines(self):
        text = "# why\n\nTauCeti-Main-Sync  # service account\n  4242\nmallory\n#ignored\n"
        self.assertEqual(parse_removed(text), ({"tauceti-main-sync", "mallory"}, {4242}))


class Plan(unittest.TestCase):
    users = [
        FLEET,
        user("alice", 10, github_id=111),
        user("Bob", 11),
        user("banned", 12, prohibit_login=True),
        user("carol", 13, github_id=333),
        user("local-dave", 14),
    ]

    def test_all_users_admits_every_login_allowed_account(self):
        add, remove = plan(
            self.users, [{"login": "banned"}, {"login": "bob"}], ["tauceti-ai-for-science"], (set(), set())
        )
        self.assertEqual(add, ["alice", "carol", "local-dave", "tauceti-ai-for-science"])
        self.assertEqual(remove, ["banned"])

    def test_removal_list_by_login_case_insensitively_and_by_id(self):
        members = [{"login": "alice"}, {"login": "Bob"}]
        add, remove = plan(self.users, members, ["tauceti-ai-for-science"], ({"bob"}, {13}))
        self.assertEqual(add, ["local-dave", "tauceti-ai-for-science"])
        self.assertEqual(remove, ["Bob"])

    def test_fleet_accounts_are_always_wanted_unless_removed(self):
        fleet = user("fleet-bot", 20, prohibit_login=True)
        users = [*self.users, fleet]
        add, _ = plan(users, [], ["Fleet-Bot"], (set(), set()), github_ids=set())
        self.assertEqual(add, ["fleet-bot"])
        add, remove = plan(users, [{"login": "fleet-bot"}], ["fleet-bot"], (set(), {20}), github_ids=set())
        self.assertEqual((add, remove), ([], ["fleet-bot"]))

    def test_merged_prs_admits_only_github_sign_ins_with_a_listed_id(self):
        # local-dave has no GitHub sign-in, so even a matching number elsewhere cannot admit him
        add, remove = plan(
            self.users, [{"login": "local-dave"}], ["tauceti-ai-for-science"], (set(), set()), github_ids={111, 14}
        )
        self.assertEqual(add, ["alice", "tauceti-ai-for-science"])
        self.assertEqual(remove, ["local-dave"])


class Sync(unittest.TestCase):
    def setUp(self):
        # The accounts that matter sit on the second page of every listing, so a listing that stops
        # after one page adds or removes the wrong people.
        self.fake = Fake(
            users=FILLERS + [FLEET, user("alice", 10, github_id=111), user("mallory", 666)],
            members=[{"login": f"filler{i}"} for i in range(55)] + [{"login": "gone"}, {"login": "mallory"}],
        )
        self.workspace = Workspace(self, removed="mallory\n", landers=[111])

    def test_adds_wanted_accounts_and_removes_everyone_else(self):
        output = quietly(sync, args(self.workspace), self.fake)
        self.assertEqual(
            self.fake.writes,
            [("DELETE", f"{BASE}/teams/3/members/gone"), ("DELETE", f"{BASE}/teams/3/members/mallory")]
            + [
                ("PUT", f"{BASE}/teams/3/members/{name}")
                for name in ["alice"] + [f"filler{i}" for i in range(55, 60)] + ["tauceti-ai-for-science"]
            ],
        )
        self.assertIn("62 members of claims-writers; 7 added, 2 removed", output)
        self.assertNotIn("Actions", output)

    def test_rerun_changes_nothing(self):
        self.fake.members = [{"login": f"filler{i}"} for i in range(60)] + [
            {"login": "alice"},
            {"login": "tauceti-ai-for-science"},
        ]
        quietly(sync, args(self.workspace), self.fake)
        self.assertEqual(self.fake.writes, [])

    def test_merged_prs_rule(self):
        quietly(sync, args(self.workspace, rule="merged-prs"), self.fake)
        self.assertEqual(
            [write for write in self.fake.writes if write[0] == "PUT"],
            [("PUT", f"{BASE}/teams/3/members/{name}") for name in ("alice", "tauceti-ai-for-science")],
        )
        self.assertEqual(len([write for write in self.fake.writes if write[0] == "DELETE"]), 57)

    def test_merged_prs_without_a_landers_file_changes_nothing(self):
        self.workspace.landers.unlink()
        with self.assertRaises(OSError):
            quietly(sync, args(self.workspace, rule="merged-prs"), self.fake)
        self.assertEqual(self.fake.writes, [])

    def test_dry_run_writes_nothing(self):
        output = quietly(sync, args(self.workspace, dry_run=True), self.fake)
        self.assertEqual(self.fake.writes, [])
        self.assertIn("would add alice (claims-writers)", output)
        self.assertIn("would remove mallory (claims-writers)", output)

    def test_missing_removal_file_is_an_empty_list(self):
        self.workspace.removed.unlink()
        output = quietly(sync, args(self.workspace), self.fake)
        self.assertIn("does not exist; no accounts are removed", output)
        self.assertNotIn(("DELETE", f"{BASE}/teams/3/members/mallory"), self.fake.writes)

    def test_creates_the_team_and_adds_the_repository(self):
        self.fake.teams = [{"id": 2, "name": "contributor-fleets"}]
        quietly(sync, args(self.workspace), self.fake)
        self.assertEqual(
            self.fake.writes[0][:2],
            ("POST", f"{BASE}/orgs/TauCetiProject/teams"),
        )
        body = self.fake.writes[0][2]
        self.assertEqual(body["units_map"], {"repo.code": "write"})
        self.assertFalse(body["includes_all_repositories"])
        self.assertFalse(body["can_create_org_repo"])
        self.assertEqual(self.fake.writes[1], ("PUT", f"{BASE}/teams/9/repos/TauCetiProject/tauceti-claims"))
        self.assertTrue(all(url.startswith(f"{BASE}/teams/9/members/") for _, url in self.fake.writes[2:]))

    def test_dry_run_of_a_missing_team(self):
        self.fake.teams = [{"id": 2, "name": "contributor-fleets"}]
        output = quietly(sync, args(self.workspace, dry_run=True), self.fake)
        self.assertEqual(self.fake.writes, [])
        self.assertIn("would create team claims-writers", output)
        self.assertIn("would add repository TauCetiProject/tauceti-claims to claims-writers", output)
        self.assertIn("would add alice", output)

    def test_adds_a_missing_repository(self):
        self.fake.team_repos = []
        quietly(sync, args(self.workspace), self.fake)
        self.assertIn(("PUT", f"{BASE}/teams/3/repos/TauCetiProject/tauceti-claims"), self.fake.writes)

    def test_guard_refuses_a_team_that_grants_more(self):
        cases = {
            "holds TauCetiProject/TauCeti": dict(team_repos=[CLAIMS, TAUCETI]),
            "includes all repositories": dict(teams=[team(includes_all_repositories=True)]),
            "grants write on repo.pulls": dict(teams=[team(units_map={"repo.code": "write", "repo.pulls": "write"})]),
            "grants admin on repo.code": dict(teams=[team(units_map={"repo.code": "admin"})]),
            "its permission is owner": dict(teams=[team(permission="owner")]),
            "does not grant write on repo.code": dict(teams=[team(units_map={"repo.code": "read"})]),
        }
        for reason, overrides in cases.items():
            fake = Fake(self.fake.users, self.fake.members, **overrides)
            with self.assertRaisesRegex(Refused, reason):
                quietly(sync, args(self.workspace), fake)
            self.assertEqual(fake.writes, [], reason)
        # the repository is missing too: still not added
        fake = Fake(self.fake.users, self.fake.members, team_repos=[TAUCETI])
        with self.assertRaises(Refused):
            quietly(sync, args(self.workspace), fake)
        self.assertEqual(fake.writes, [])

    def test_never_the_content_repository_or_another_team(self):
        for overrides, reason in (
            (dict(repository="TauCeti"), "never grants anything on it"),
            (dict(team="Contributor-Fleets"), "never changes it"),
            (dict(team="Owners"), "never changes it"),
        ):
            self.fake.teams = [{"id": 2, "name": "contributor-fleets"}]
            with self.assertRaisesRegex(Refused, reason):
                quietly(sync, SimpleNamespace(**vars(args(self.workspace)) | overrides), self.fake)
            self.assertEqual(self.fake.writes, [], overrides)

    def test_unwanted_members_are_removed_before_the_repository_is_added(self):
        self.fake.team_repos = []
        quietly(sync, args(self.workspace), self.fake)
        attach = self.fake.writes.index(("PUT", f"{BASE}/teams/3/repos/TauCetiProject/tauceti-claims"))
        self.assertEqual({method for method, _ in self.fake.writes[:attach]}, {"DELETE"})
        self.assertEqual({method for method, _ in self.fake.writes[attach + 1 :]}, {"PUT"})

    def test_a_failed_listing_of_members_does_not_add_the_repository(self):
        self.fake.team_repos = []

        def get(method, url, token, scheme="token", body=None):
            if "/members?" in url:
                raise OSError("unavailable")
            return self.fake(method, url, token, scheme, body)

        with self.assertRaises(OSError):
            quietly(sync, args(self.workspace), get)
        self.assertEqual(self.fake.writes, [])

    def test_a_failing_addition_does_not_hold_back_removals(self):
        def get(method, url, token, scheme="token", body=None):
            if method == "PUT" and url.endswith("/members/alice"):
                raise OSError("unavailable")
            return self.fake(method, url, token, scheme, body)

        with self.assertRaises(OSError):
            quietly(sync, args(self.workspace), get)
        self.assertIn(("DELETE", f"{BASE}/teams/3/members/mallory"), self.fake.writes)

    def test_empty_user_listing_changes_nothing(self):
        self.fake.users = []
        with self.assertRaisesRegex(Refused, "no users"):
            quietly(sync, args(self.workspace), self.fake)
        self.assertEqual(self.fake.writes, [])

    def test_a_failed_later_page_changes_nothing(self):
        for broken in ("admin/users?limit=50&page=2", "members?limit=50&page=2"):
            self.fake.writes = []

            def get(method, url, token, scheme="token", body=None, broken=broken):
                if url.endswith(broken):
                    raise OSError("unavailable")
                return self.fake(method, url, token, scheme, body)

            with self.assertRaises(OSError):
                quietly(sync, args(self.workspace), get)
            self.assertEqual(self.fake.writes, [], broken)

    def test_actions_enabled_is_an_error_line(self):
        self.fake.org_repos = [dict(CLAIMS, has_actions=True)]
        output = quietly(sync, args(self.workspace, dry_run=True), self.fake)
        self.assertIn(
            "ERROR: TauCetiProject/tauceti-claims has Actions enabled; native leases refuse it until an owner "
            "turns Actions off",
            output,
        )
        self.fake.org_repos = [{"full_name": "TauCetiProject/tauceti-claims"}]
        output = quietly(sync, args(self.workspace, dry_run=True), self.fake)
        self.assertIn("could not check whether TauCetiProject/tauceti-claims has Actions enabled", output)

    def test_main_exits_nonzero_on_refusal(self):
        token = self.workspace.root / "token"
        token.write_text("fj\n")
        self.fake.users = []
        fake = self.fake
        patch = mock.patch.object(module, "sync", lambda parsed: sync(parsed, fake))
        patch.start()
        self.addCleanup(patch.stop)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as exit:
            main(
                [
                    "--forgejo-url",
                    "https://forge.example",
                    "--forgejo-token-file",
                    str(token),
                    "--removed-file",
                    str(self.workspace.removed),
                ]
            )
        self.assertEqual(exit.exception.code, 1)
        self.assertIn("ERROR: Forgejo listed no users; changing nothing", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
