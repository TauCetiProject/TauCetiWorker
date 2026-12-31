#!/usr/bin/env python3
"""The queue's bump push (tauceti_queue/bump_push.py and `POST /bump-push`) against real Git repositories.

A bare "canonical" repository stands in for TauCeti, a bare "fork" for the worker's own fork, and a
clone for the service's content clone. The fake adapter fetches and pushes with plain Git, so every
history and tree check runs on real objects. Covered: a TauCeti/ repair is pushed as a fast-forward;
merging main is accepted; workflow, pin, root and symlink changes, rewrites, other branches, other
callers, other sources, held or human PRs and moved heads are refused with the right code; a replay
is reported without a push; the temporary refs are removed; the HTTP route maps the outcomes; and
scripts/git-safe-push, run against that route, repeats a push of its own only as a check.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import http.client
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

from tauceti_queue import bump_push, server  # noqa: E402
from tauceti_queue.ports import FastForwardResult  # noqa: E402

SAFE_PUSH = REPO / "scripts/git-safe-push"
TAUCETI = "TauCetiProject/TauCeti"
BRANCH = "bump-mathlib/" + "c" * 40
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def git(repo, *args, check=True):
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, env={**os.environ, **GIT_ENV}
    )
    if check and result.returncode:
        raise AssertionError(f"git {args}: {result.stderr}")
    return result.stdout.strip()


def commit(work, files, message, *, symlinks=()):
    for path, text in files.items():
        target = Path(work) / path
        if text is None:
            target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    for path, destination in symlinks:
        (Path(work) / path).symlink_to(destination)
    git(work, "add", "-A")
    git(work, "commit", "-qm", message)
    return git(work, "rev-parse", "HEAD")


class Adapter:
    """The adapter surface the service uses, over local repositories."""

    def __init__(self, root):
        self.origin = root / "canonical.git"
        self.clone_dir = str(root / "content")
        self.pull = {}
        self.pushes = []

    class client:  # noqa: N801 - replaced per instance
        pass

    def get_json(self, path, tolerate=()):
        return (200, json.loads(json.dumps(self.pull))) if self.pull else (404, None)

    def fetch_refs(self, repo, refspecs):
        git(self.clone_dir, "fetch", "--no-tags", "--quiet", str(self.origin), *refspecs)

    def ref_sha(self, repo, ref):
        return git(self.origin, "rev-parse", "--verify", "--quiet", f"refs/{ref}", check=False) or None

    def fast_forward_leased(self, repo, branch, expected, tip):
        current = self.ref_sha(repo, f"heads/{branch}")
        if current != expected:
            return FastForwardResult(False, current, "parent changed before the push")
        self.pushes.append((branch, expected, tip))
        git(self.clone_dir, "push", "--quiet", str(self.origin), f"{tip}:refs/heads/{branch}")
        return FastForwardResult(True, expected)


class BumpPushTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        root = self.tmp
        self.adapter = Adapter(root)
        self.adapter.client = type("Client", (), {"get_json": staticmethod(self.adapter.get_json)})
        git(root, "init", "-q", "--bare", "canonical.git")
        git(root, "init", "-q", "--bare", "fork.git")
        git(root, "init", "-q", "content")
        self.work = root / "work"
        git(root, "init", "-q", "-b", "main", "work")
        self.main = commit(
            self.work,
            {
                "TauCeti/A.lean": "a\n",
                ".github/workflows/ci.yml": "on: pull_request_target\n",
                "lake-manifest.json": "old\n",
                "lean-toolchain": "v1\n",
                "TauCeti.lean": "\n",
            },
            "main",
        )
        git(self.work, "push", "-q", str(self.adapter.origin), "main:refs/heads/main")
        git(self.work, "checkout", "-q", "-b", "bump")
        self.head = commit(self.work, {"lake-manifest.json": "new\n", "lean-toolchain": "v2\n"}, "bump")
        git(self.work, "push", "-q", str(self.adapter.origin), f"bump:refs/heads/{BRANCH}")
        self.adapter.pull = {
            "state": "open",
            "draft": False,
            "user": {"login": "tauceti-review-bot[bot]", "type": "Bot"},
            "head": {"sha": self.head, "ref": BRANCH, "repo": {"full_name": TAUCETI}},
            "base": {"ref": "main", "repo": {"full_name": TAUCETI}},
            "labels": [],
        }
        self.service = bump_push.BumpPushService(
            self.adapter,
            TAUCETI,
            frozenset({"tauceti-ai-for-science"}),
            source_url=lambda repository: str(root / "fork.git"),
        )

    def tearDown(self):
        subprocess.run(["rm", "-rf", str(self.tmp)], check=False)

    def stage(self, tip):
        git(self.work, "push", "-q", "-f", str(self.tmp / "fork.git"), f"{tip}:refs/heads/tauceti-bump-push/7")

    def body(self, tip, /, **changes):
        return {
            "repository": TAUCETI,
            "pr": 7,
            "ref": BRANCH,
            "expected": self.head,
            "tip": tip,
            "source_repository": "tauceti-ai-for-science/TauCeti",
            "source_ref": "tauceti-bump-push/7",
        } | changes

    def submit(self, tip, /, login="tauceti-ai-for-science", **changes):
        self.stage(tip)
        return self.service.submit(login, self.body(tip, **changes))

    def assert_code(self, code, tip, /, **changes):
        with self.assertRaises(bump_push.BumpPushError) as raised:
            self.submit(tip, **changes)
        self.assertEqual(raised.exception.code, code, str(raised.exception))
        self.assertEqual(self.adapter.ref_sha(TAUCETI, f"heads/{BRANCH}"), self.head, "nothing pushed")
        return str(raised.exception)

    def test_a_repair_under_tauceti_is_pushed_as_a_fast_forward(self):
        tip = commit(self.work, {"TauCeti/A.lean": "fixed\n", "TauCeti/B.lean": "new\n"}, "repair")
        result = self.submit(tip)
        self.assertEqual((result["pushed"], result["tip"]), (True, tip))
        self.assertEqual(self.adapter.ref_sha(TAUCETI, f"heads/{BRANCH}"), tip)
        self.assertEqual(git(self.adapter.clone_dir, "for-each-ref", bump_push.REF_NAMESPACE), "", "refs dropped")
        # A replay after a lost acknowledgement pushes nothing more.
        self.adapter.pull["head"]["sha"] = tip
        again = self.service.submit("tauceti-ai-for-science", self.body(tip))
        self.assertTrue(again["already"])
        self.assertEqual(len(self.adapter.pushes), 1)

    def test_merging_main_brings_main_files_along(self):
        git(self.work, "checkout", "-q", "main")
        commit(self.work, {".github/workflows/ci.yml": "on: [pull_request_target]\n", "Scripts/x.py": "1\n"}, "infra")
        git(self.work, "push", "-q", str(self.adapter.origin), "main:refs/heads/main")
        git(self.work, "checkout", "-q", "bump")
        git(self.work, "merge", "-q", "--no-edit", "main")
        tip = commit(self.work, {"TauCeti/A.lean": "fixed\n"}, "repair")
        self.assertTrue(self.submit(tip)["pushed"])

    def test_workflow_and_other_paths_outside_tauceti_are_refused(self):
        workflow = commit(self.work, {".github/workflows/ci.yml": "on: push\n"}, "workflow")
        self.assertIn(".github/workflows/ci.yml", self.assert_code("push-refused", workflow))
        git(self.work, "reset", "-q", "--hard", self.head)
        root = commit(self.work, {"TauCeti.lean": "import Evil\n", "Scripts/new.sh": "x\n"}, "root")
        detail = self.assert_code("push-refused", root)
        self.assertIn("TauCeti.lean", detail)
        self.assertIn("Scripts/new.sh", detail)

    def test_the_pins_stay_even_as_main_has_them(self):
        tip = commit(self.work, {"lake-manifest.json": "old\n", "TauCeti/A.lean": "b\n"}, "revert pin")
        self.assertIn("lake-manifest.json", self.assert_code("push-refused", tip))

    def on_main(self, files, message):
        git(self.work, "checkout", "-q", "main")
        made = commit(self.work, files, message)
        git(self.work, "push", "-q", str(self.adapter.origin), "main:refs/heads/main")
        git(self.work, "checkout", "-q", "bump")
        return made

    def lake_configured_bump(self):
        """The bump branch at a head that already has main's first lakefile.toml."""
        self.on_main({"lakefile.toml": 'name = "TauCeti"\n'}, "lake config")
        git(self.work, "merge", "-q", "--no-edit", "main")
        self.head = git(self.work, "rev-parse", "HEAD")
        git(self.work, "push", "-q", str(self.adapter.origin), f"bump:refs/heads/{BRANCH}")
        self.adapter.pull["head"]["sha"] = self.head

    def test_merging_main_takes_mains_lake_configuration(self):
        # https://github.com/TauCetiProject/TauCeti/pull/63449: main changed lakefile.toml under an
        # open bump. CI refuses a lakefile that differs from main or the merge base, so merging main
        # must be able to bring main's lakefile along.
        self.lake_configured_bump()
        self.on_main({"lakefile.toml": 'name = "TauCeti"\nweak = 1\n', "lakefile.lean": "-- main\n"}, "change")
        git(self.work, "merge", "-q", "--no-edit", "main")
        tip = commit(self.work, {"TauCeti/A.lean": "fixed\n"}, "repair")
        self.assertTrue(self.submit(tip)["pushed"])
        self.assertEqual(git(self.work, "show", f"{tip}:lake-manifest.json"), "new")
        self.assertEqual(git(self.work, "show", f"{tip}:lean-toolchain"), "v2")
        self.assertEqual(git(self.work, "show", f"{tip}:lakefile.toml"), git(self.work, "show", "main:lakefile.toml"))

    def test_a_merge_of_main_stays_valid_after_main_moves_on(self):
        self.lake_configured_bump()
        self.on_main({"lakefile.toml": 'name = "TauCeti"\nweak = 1\n'}, "first change")
        git(self.work, "merge", "-q", "--no-edit", "main")
        tip = commit(self.work, {"TauCeti/A.lean": "fixed\n"}, "repair")
        self.on_main({"lakefile.toml": 'name = "TauCeti"\nweak = 2\n'}, "second change")
        self.assertTrue(self.submit(tip)["pushed"])

    def test_the_lake_configuration_comes_only_from_a_merge_of_main(self):
        self.lake_configured_bump()
        self.on_main({"lakefile.toml": 'name = "TauCeti"\nweak = 1\n', "lakefile.lean": "-- main\n"}, "change")
        # main's lakefile copied without merging main: the merge base still has the old one.
        copied = commit(self.work, {"lakefile.toml": 'name = "TauCeti"\nweak = 1\n'}, "copy")
        self.assertIn("lakefile.toml", self.assert_code("push-refused", copied))
        git(self.work, "reset", "-q", "--hard", self.head)
        git(self.work, "merge", "-q", "--no-edit", "main")
        merged = git(self.work, "rev-parse", "HEAD")
        own = commit(self.work, {"lakefile.toml": 'name = "TauCeti"\n[[require]]\nname = "evil"\n'}, "own")
        self.assertIn("lakefile.toml", self.assert_code("push-refused", own))
        git(self.work, "reset", "-q", "--hard", merged)
        dropped = commit(self.work, {"lakefile.toml": None}, "drop")
        self.assertIn("lakefile.toml", self.assert_code("push-refused", dropped))
        git(self.work, "reset", "-q", "--hard", merged)
        # Keeping the branch's older lakefile.toml after the merge is no change, so the service allows
        # it; CI then refuses it against the merge base, as it did for #63449.
        self.assertTrue(self.submit(commit(self.work, {"lakefile.toml": 'name = "TauCeti"\n'}, "keep"))["pushed"])

    def test_symlinks_under_tauceti_are_refused(self):
        tip = commit(self.work, {}, "link", symlinks=[("TauCeti/L.lean", "/etc/passwd")])
        self.assertIn("TauCeti/L.lean", self.assert_code("push-refused", tip))

    def test_history_may_not_be_rewritten(self):
        git(self.work, "checkout", "-q", "-b", "other", self.main)
        tip = commit(self.work, {"TauCeti/A.lean": "b\n"}, "not on the branch")
        self.assert_code("push-refused", tip)

    def test_the_pull_request_must_be_an_open_unheld_bot_bump_at_the_expected_head(self):
        tip = commit(self.work, {"TauCeti/A.lean": "b\n"}, "repair")
        for change, code in [
            ({"labels": [{"name": "hold"}]}, "push-refused"),
            ({"labels": [{"name": "bors-staging"}]}, "push-refused"),
            ({"user": {"login": "someone", "type": "User"}}, "push-refused"),
            ({"draft": True}, "push-refused"),
            ({"state": "closed"}, "push-refused"),
            ({"base": {"ref": "release", "repo": {"full_name": TAUCETI}}}, "push-refused"),
            ({"head": {"sha": "d" * 40, "ref": BRANCH, "repo": {"full_name": TAUCETI}}}, "stale-head"),
            ({"head": {"sha": self.head, "ref": BRANCH, "repo": {"full_name": "x/TauCeti"}}}, "push-refused"),
        ]:
            saved = dict(self.adapter.pull)
            self.adapter.pull.update(change)
            self.assert_code(code, tip)
            self.adapter.pull = saved

    def test_a_moved_branch_or_a_different_staged_commit_is_stale(self):
        tip = commit(self.work, {"TauCeti/A.lean": "b\n"}, "repair")
        other = commit(self.work, {"TauCeti/A.lean": "c\n"}, "more")
        self.stage(other)
        with self.assertRaises(bump_push.BumpPushError) as raised:
            self.service.submit("tauceti-ai-for-science", self.body(tip))
        self.assertEqual(raised.exception.code, "stale-head")

    def test_a_pull_request_held_while_the_repair_is_checked_is_not_pushed(self):
        tip = commit(self.work, {"TauCeti/A.lean": "b\n"}, "repair")
        check = self.service._check_tree

        def hold_during_check(*args):
            check(*args)
            self.adapter.pull["labels"] = [{"name": "hold"}]

        self.service._check_tree = hold_during_check
        self.assert_code("push-refused", tip)
        self.assertEqual(self.adapter.pushes, [])

    def test_the_callers_objects_reach_the_content_clone_only_after_the_checks(self):
        bad = commit(self.work, {".github/workflows/ci.yml": "evil\n"}, "workflow")
        self.assert_code("push-refused", bad)
        present = subprocess.run(["git", "-C", self.adapter.clone_dir, "cat-file", "-e", bad], capture_output=True)
        self.assertNotEqual(present.returncode, 0, "refused objects stay out of the content clone")
        self.assertEqual([p for p in self.tmp.iterdir() if p.name.startswith("bump-push-")], [], "scratch removed")

    def test_callers_branches_and_sources_are_checked_before_any_read(self):
        tip = commit(self.work, {"TauCeti/A.lean": "b\n"}, "repair")
        self.adapter.pull = {}
        for login, changes, error in [
            ("someone-else", {}, PermissionError),
            ("tauceti-ai-for-science", {"ref": "main"}, PermissionError),
            ("tauceti-ai-for-science", {"ref": "lint-repair/x"}, PermissionError),
            ("tauceti-ai-for-science", {"ref": "bump-mathlib/../main"}, ValueError),
            ("tauceti-ai-for-science", {"source_repository": "mallory/TauCeti"}, PermissionError),
            ("tauceti-ai-for-science", {"repository": "x/y"}, ValueError),
            ("tauceti-ai-for-science", {"tip": self.head}, ValueError),
            ("tauceti-ai-for-science", {"pr": True}, ValueError),
        ]:
            with self.assertRaises(error, msg=str(changes)):
                self.service.submit(login, self.body(tip, **changes))

    def serve(self):
        """The real HTTP server with this fixture's adapter; returns (controller, httpd)."""
        self.adapter.user_for_token = lambda token: {"ghp_fleet": ("tauceti-ai-for-science", 1)}.get(token)
        self.adapter.repository_admin = lambda login, repo=None: False
        config = server.ServerConfig(
            webhook_secret=b"s",
            repositories={1: TAUCETI},
            adapter=self.adapter,
            port=0,
            revision="r",
            bump_push_logins=frozenset({"tauceti-ai-for-science"}),
            bump_push_source_url=lambda repository: str(self.tmp / "fork.git"),
        )
        controller = type("Controller", (), {"canonical_branch": "main", "store": None})()
        httpd = server.create_server(controller, config)
        server.serve_in_thread(httpd)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return controller, httpd

    def test_the_route(self):
        tip = commit(self.work, {"TauCeti/A.lean": "b\n"}, "repair")
        self.stage(tip)
        controller, httpd = self.serve()

        def post(body, token="ghp_fleet"):
            connection = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=30)
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            connection.request("POST", "/bump-push", body=json.dumps(body).encode(), headers=headers)
            response = connection.getresponse()
            status = response.status
            response.read()
            connection.close()
            return status

        self.assertEqual(post(self.body(tip), token=None), 401)
        self.assertEqual(post(self.body(tip), token="ghp_unknown"), 401)
        self.assertEqual(post(self.body(tip, ref="main")), 403)
        self.assertEqual(post(self.body(tip, expected="e" * 40)), 409)
        bad = commit(self.work, {".github/workflows/ci.yml": "x\n"}, "workflow")
        self.stage(bad)
        self.assertEqual(post(self.body(bad)), 422)
        self.stage(tip)
        self.assertEqual(post(self.body(tip)), 200)
        self.assertEqual(self.adapter.ref_sha(TAUCETI, f"heads/{BRANCH}"), tip)
        # Off unless configured: the route does not exist.
        plain = server.create_server(controller, server.ServerConfig(b"s", {1: TAUCETI}, self.adapter, port=0))
        self.assertIsNone(plain.bump_push)
        plain.server_close()

    def wrapper(self):
        """A bump round's git-safe-push, pushing this checkout's HEAD through the real route."""
        _controller, httpd = self.serve()

        def live_pull(path, tolerate=()):
            # GitHub's PR head follows the branch; a deleted branch leaves the PR at its last head.
            self.adapter.pull["head"]["sha"] = self.live() or self.adapter.pull["head"]["sha"]
            return self.adapter.get_json(path, tolerate)

        self.adapter.client.get_json = staticmethod(live_pull)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TAUCETI_PUSH_", "TAUCETI_CLAIM_"))}
        env |= GIT_ENV | {
            "GH_TOKEN": "ghp_fleet",
            "no_proxy": "127.0.0.1",
            "TAUCETI_PUSH_REF": BRANCH,
            "TAUCETI_PUSH_EXPECT": self.head,
            "TAUCETI_PUSH_REMOTE": f"https://github.com/{TAUCETI}",
            "TAUCETI_PUSH_SCOPE": "round-1",
            "TAUCETI_PUSH_SERVICE": f"http://127.0.0.1:{httpd.server_address[1]}",
            "TAUCETI_PUSH_STAGING": str(self.tmp / "fork.git"),
            "TAUCETI_PUSH_STAGING_REPOSITORY": "tauceti-ai-for-science/TauCeti",
            "TAUCETI_PUSH_PR": "7",
            "TAUCETI_PUSH_REPOSITORY": TAUCETI,
        }
        return lambda: subprocess.run([str(SAFE_PUSH)], cwd=self.work, env=env, capture_output=True, text=True)

    def live(self):
        return self.adapter.ref_sha(TAUCETI, f"heads/{BRANCH}")

    def test_the_wrapper_may_repeat_a_push_that_landed(self):
        push = self.wrapper()
        for number, text in enumerate(("b\n", "c\n"), 1):
            tip = commit(self.work, {"TauCeti/A.lean": text}, "repair")
            for attempt in ("push", "replay", "second replay"):
                with self.subTest(number=number, attempt=attempt):
                    result = push()
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.live(), tip)
                    self.assertEqual(len(self.adapter.pushes), number, "a replay writes nothing")

    def test_a_replay_through_the_wrapper_notices_a_moved_branch(self):
        push = self.wrapper()
        own = commit(self.work, {"TauCeti/A.lean": "b\n"}, "repair")
        self.assertEqual(push().returncode, 0)
        git(self.work, "checkout", "-q", "-b", "other")
        foreign = commit(self.work, {"TauCeti/A.lean": "theirs\n"}, "someone else")
        git(self.work, "checkout", "-q", "bump")
        origin = str(self.adapter.origin)
        for name, source in (("foreign", foreign), ("reset to the starting head", self.head), ("deleted", "")):
            with self.subTest(name):
                git(self.work, "push", "-q", "-f", origin, f"{own}:refs/heads/{BRANCH}")
                self.assertEqual(push().returncode, 0)
                git(self.work, "push", "-q", "-f", origin, f"{source}:refs/heads/{BRANCH}")
                result = push()
                self.assertEqual(result.returncode, 78, result.stderr)
                self.assertEqual(self.live(), source or None)
                self.assertEqual(len(self.adapter.pushes), 1)


if __name__ == "__main__":
    unittest.main()
