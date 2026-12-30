#!/usr/bin/env python3
"""A round may push its branch again on top of its own last push (scripts/git-safe-push).

TAUCETI_PUSH_EXPECT names the head the round started from, so a fix round that pushed once was refused
as stale when it later pushed a merge of main it had verified. git-safe-push now expects the round's own
last confirmed push. These tests pin what must stay refused: any head this round did not push, a branch
put back to the starting head, and a record that belongs to another round, start, branch or remote.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SAFE_PUSH = Path(__file__).resolve().parents[1] / "scripts/git-safe-push"
IDENTITY = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}
STALE = 78


class SafePushOwnHead(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.work, self.remote = self.tmp / "work", self.new_remote("remote.git")
        self.git("init", "-q", str(self.work), cwd=self.tmp)
        self.start = self.commit("start")
        self.seed(self.remote, "pr", self.start)

    def git(self, *args, cwd=None):
        env = {**os.environ, **IDENTITY}
        return subprocess.run(
            ["git", *args], cwd=cwd or self.work, env=env, capture_output=True, text=True, check=True
        ).stdout.strip()

    def new_remote(self, name):
        self.git("init", "-q", "--bare", str(self.tmp / name), cwd=self.tmp)
        return self.tmp / name

    def commit(self, message):
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def seed(self, remote, branch, oid):
        """Somebody else's update: a push that does not go through this round's wrapper."""
        self.git("push", "-q", "--force", str(remote), f"{oid}:refs/heads/{branch}")

    def head(self, branch="pr", remote=None):
        return self.git("ls-remote", str(remote or self.remote), f"refs/heads/{branch}").split("\t")[0]

    def push(self, *, branch="pr", expect=None, scope="round-1", remote=None, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TAUCETI_PUSH_", "TAUCETI_CLAIM_"))}
        env.update(TAUCETI_PUSH_REMOTE=str(remote or self.remote), TAUCETI_PUSH_REF=branch, **extra)
        env["TAUCETI_PUSH_EXPECT"] = self.start if expect is None else expect
        if scope:
            env["TAUCETI_PUSH_SCOPE"] = scope
        return subprocess.run([str(SAFE_PUSH)], cwd=self.work, env=env, capture_output=True, text=True).returncode

    def foreign(self, parent):
        return self.git("commit-tree", f"{parent}^{{tree}}", "-p", parent, "-m", "someone else")

    def test_later_pushes_build_on_the_rounds_own(self):
        for message in ("fix", "merge main", "one more"):
            oid = self.commit(message)
            self.assertEqual(self.push(), 0)
            self.assertEqual(self.head(), oid)

    def test_own_push_may_be_rewritten(self):
        self.commit("fix")
        self.assertEqual(self.push(), 0)
        self.git("reset", "-q", "--hard", self.start)
        rebased = self.commit("rebased fix")
        self.assertEqual(self.push(), 0)
        self.assertEqual(self.head(), rebased)

    def test_foreign_push_between_is_refused(self):
        own = self.commit("fix")
        self.assertEqual(self.push(), 0)
        other = self.foreign(own)
        self.seed(self.remote, "pr", other)
        self.commit("merge main")
        self.assertEqual(self.push(), STALE)
        self.assertEqual(self.push(), STALE)  # the refusal leaves nothing a retry could use
        self.assertEqual(self.head(), other)

    def test_reset_to_the_starting_head_is_refused(self):
        self.commit("fix")
        self.assertEqual(self.push(), 0)
        self.seed(self.remote, "pr", self.start)
        self.commit("merge main")
        self.assertEqual(self.push(), STALE)
        self.assertEqual(self.head(), self.start)

    def test_deleted_branch_is_not_recreated(self):
        self.commit("fix")
        self.assertEqual(self.push(), 0)
        self.git("push", "-q", str(self.remote), ":refs/heads/pr")
        self.commit("merge main")
        self.assertEqual(self.push(), STALE)
        self.assertEqual(self.head(), "")

    def test_someone_elses_commit_already_there_is_not_adopted(self):
        # The agent checked out the other push and ran the wrapper: "up to date" is not a push.
        other = self.foreign(self.start)
        self.seed(self.remote, "pr", other)
        self.git("reset", "-q", "--hard", other)
        self.assertEqual(self.push(), 0)
        self.git("reset", "-q", "--hard", self.start)
        self.commit("fix without the other commit")
        self.assertEqual(self.push(), STALE)
        self.assertEqual(self.head(), other)

    def test_create_only_then_second_push(self):
        self.commit("new branch")
        self.assertEqual(self.push(branch="new", expect=""), 0)
        second = self.commit("follow-up")
        self.assertEqual(self.push(branch="new", expect=""), 0)
        self.assertEqual(self.head("new"), second)
        # Another round that means to create the same branch still collides with it.
        self.commit("other round")
        self.assertEqual(self.push(branch="new", expect="", scope="round-2"), STALE)
        self.assertEqual(self.head("new"), second)

    def test_records_of_another_round_start_branch_or_remote_are_ignored(self):
        own = self.commit("fix")
        self.assertEqual(self.push(), 0)
        elsewhere = self.new_remote("elsewhere.git")
        self.seed(self.remote, "other", own)
        self.seed(elsewhere, "pr", own)
        self.commit("next")
        for name, where in {
            "round": dict(scope="round-2"),
            "start": dict(expect=self.foreign(self.start)),
            "branch": dict(branch="other"),
            "remote": dict(remote=elsewhere),
        }.items():
            with self.subTest(name):
                self.assertEqual(self.push(**where), STALE)

    def test_no_scope_keeps_one_push(self):
        own = self.commit("fix")
        self.assertEqual(self.push(scope=None), 0)
        self.commit("merge main")
        self.assertEqual(self.push(scope=None), STALE)
        self.assertEqual(self.head(), own)

    def test_unconfirmed_push_is_not_recorded(self):
        # The remote accepts the push, but the connection drops before it says so.
        real = subprocess.run(["which", "git"], capture_output=True, text=True, check=True).stdout.strip()
        fake = self.tmp / "bin/git"
        fake.parent.mkdir()
        fake.write_text(
            f'#!/bin/sh\ncase " $* " in *" push "*) {real} "$@" >/dev/null 2>&1; exit 128 ;; esac\nexec {real} "$@"\n'
        )
        fake.chmod(0o755)
        own = self.commit("fix")
        self.assertEqual(self.push(PATH=f"{fake.parent}:{os.environ['PATH']}"), 1)
        self.assertEqual(self.head(), own)
        self.commit("merge main")
        self.assertEqual(self.push(), STALE)
        self.assertEqual(self.head(), own)

    def test_import_repair_still_passes_its_exact_head(self):
        # Its check authorizes one inspected head, so it must see that head, never the round's own push.
        seen = self.tmp / "seen"
        check = self.tmp / "check.py"
        check.write_text(f"import sys\nopen({str(seen)!r}, 'a').write(sys.argv[2] + '\\n')\n")
        claim = self.tmp / "claim.sh"
        claim.write_text("#!/bin/sh\nexit 0\n")
        claim.chmod(0o755)
        repair = dict(
            TAUCETI_IMPORT_REPAIR="[]",
            TAUCETI_IMPORT_PYTHON="python3",
            TAUCETI_IMPORT_CHECK=str(check),
            TAUCETI_CLAIM_KEY="branch/1",
            TAUCETI_CLAIM_SH=str(claim),
        )
        self.commit("imports")
        self.assertEqual(self.push(**repair), 0)
        self.commit("more")
        self.assertEqual(self.push(**repair), STALE)
        self.assertEqual(seen.read_text().split(), [self.start, self.start])


if __name__ == "__main__":
    unittest.main()
