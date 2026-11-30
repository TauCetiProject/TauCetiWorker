#!/usr/bin/env python3
"""Exact native snapshots, unavailable proof and concurrent head/base changes."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import copy
import fcntl
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tauceti_tools.forge import Forge, ForgeError, RepositoryRef

from tauceti_worker import source_mergeability as probe

HEAD, BASE, OTHER = "a" * 40, "b" * 40, "c" * 40
FORGE = Forge("forgejo", "https://forge.example")


class Mergeability(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, TAUCETI_BASE_BRANCH="main")
        environment.start()
        self.addCleanup(environment.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        self.row = {
            "state": "open",
            "draft": False,
            "mergeable": False,
            "head": {"sha": HEAD, "ref": "feature", "repo": {"full_name": "owner/project"}},
            "base": {"sha": BASE, "ref": "main"},
        }
        self.source = SimpleNamespace(
            validate_binding=Mock(),
            live_pull=Mock(side_effect=lambda _: copy.deepcopy(self.row)),
            identity=object(),
            api=SimpleNamespace(_token="fixture-token"),
            repo="owner/project",
            repository=SimpleNamespace(forge=FORGE),
            _mergeability_cache={},
        )
        # A private store fetching from a base repository and a fork, both serving branch tips.
        self.remote = {"refs/heads/feature": HEAD, "refs/heads/main": BASE}
        self.fork = {"refs/heads/feature": HEAD}
        self.served = {HEAD, BASE}  # commits the base repository serves by ID
        self.local, self.objects = {}, set()
        self.fail_fetches = []  # errors raised by the next fetches, in order
        self.git = Mock()
        self.git.fetch_refs.side_effect = self.fetch_refs
        self.git.fetch_branch.side_effect = self.fetch_branch
        self.git.local_ref_sha.side_effect = self.local_ref_sha
        self.git._commit.side_effect = self.commit
        self.git.mergeability.return_value = "CONFLICTING"
        factory = patch.object(probe, "ForgejoGitSource", return_value=self.git)
        self.factory = factory.start()
        self.addCleanup(factory.stop)

    def _failing(self):
        if self.fail_fetches:
            raise self.fail_fetches.pop(0)

    def fetch_refs(self, repo, specs):
        self._failing()
        for spec in specs:
            if "+" not in spec:
                if spec not in self.served:
                    raise ForgeError("source Git operation failed")
                self.objects.add(spec)
                continue
            source, destination = spec.removeprefix("+").split(":")
            if source not in self.remote:
                raise ForgeError("source Git operation failed")
            self.local[destination] = self.remote[source]
            self.objects.add(self.remote[source])

    def fetch_branch(self, repo, head_repository, branch, destination):
        self._failing()
        if "refs/heads/" + branch not in self.fork:
            raise ForgeError("source Git operation failed")
        self.local[destination] = self.fork["refs/heads/" + branch]
        self.objects.add(self.local[destination])

    def local_ref_sha(self, ref):
        if ref not in self.local:
            raise ForgeError("source Git operation failed")
        return self.local[ref]

    def commit(self, sha):
        if sha not in self.objects:
            raise ForgeError("source Git operation failed")

    def resolve(self):
        return probe.resolve(self.source, self.state, 7, HEAD)

    def test_exact_proof_uses_the_head_branch_and_caches_the_pair(self):
        self.assertEqual(self.resolve(), "CONFLICTING")
        self.git.fetch_refs.assert_called_once_with(
            "owner/project", ["+refs/heads/feature:refs/mergeability/head", "+refs/heads/main:refs/mergeability/base"]
        )
        self.git.fetch_branch.assert_not_called()
        self.git.mergeability.assert_called_once_with("owner/project", HEAD, BASE)
        self.assertEqual(self.resolve(), "CONFLICTING")
        self.git.fetch_refs.assert_called_once()
        self.row["base"]["sha"] = self.remote["refs/heads/main"] = OTHER
        self.git.mergeability.return_value = "MERGEABLE"
        self.assertEqual(self.resolve(), "MERGEABLE")
        self.assertEqual(self.git.fetch_refs.call_count, 2)

    def test_retained_base_is_not_fetched_again(self):
        self.assertEqual(self.resolve(), "CONFLICTING")
        self.source._mergeability_cache.clear()
        self.git.reset_mock()
        self.row["head"]["sha"] = self.remote["refs/heads/feature"] = OTHER
        self.served.add(OTHER)
        self.assertEqual(probe.resolve(self.source, self.state, 7, OTHER), "CONFLICTING")
        self.git.fetch_refs.assert_called_once_with("owner/project", ["+refs/heads/feature:refs/mergeability/head"])

    def test_pull_ref_is_never_fetched(self):
        # Forgejo's refs/pull/N/head can stay on an old commit (TauCeti decision 245).
        self.remote["refs/pull/7/head"] = OTHER
        self.assertEqual(self.resolve(), "CONFLICTING")
        for call in self.git.method_calls:
            self.assertNotIn("refs/pull/", repr(call))

    def test_fork_head_is_fetched_from_its_own_repository(self):
        # A stale pull ref leaves a fork's head only in the fork: the base repository lacks it.
        self.row["head"]["repo"] = {"full_name": "writer/project"}
        del self.remote["refs/heads/feature"]
        self.served.discard(HEAD)
        self.assertEqual(self.resolve(), "CONFLICTING")
        self.git.fetch_refs.assert_called_once_with("owner/project", ["+refs/heads/main:refs/mergeability/base"])
        self.git.fetch_branch.assert_called_once_with(
            "owner/project", RepositoryRef(FORGE, "writer/project"), "feature", "refs/mergeability/head"
        )
        self.git.mergeability.assert_called_once_with("owner/project", HEAD, BASE)

    def test_moved_or_missing_head_branch_falls_back_to_the_exact_head_commit(self):
        for case in ("moved", "missing", "deleted-fork", "fork-fetch-failed"):
            with self.subTest(case=case):
                self.source._mergeability_cache.clear()
                self.git.reset_mock()
                self.local.clear()
                self.objects.clear()
                self.row["head"]["repo"] = {"full_name": "owner/project"}
                self.remote["refs/heads/feature"] = self.fork["refs/heads/feature"] = HEAD
                if case == "moved":
                    self.remote["refs/heads/feature"] = OTHER
                elif case == "missing":
                    del self.remote["refs/heads/feature"]
                elif case == "deleted-fork":
                    self.row["head"]["repo"] = None
                else:
                    self.row["head"]["repo"] = {"full_name": "writer/project"}
                    del self.fork["refs/heads/feature"]
                self.assertEqual(self.resolve(), "CONFLICTING")
                # The head by ID; the base too, unless an earlier fetch of this probe brought it.
                self.assertIn(
                    self.git.fetch_refs.call_args_list[-1].args,
                    [("owner/project", [HEAD]), ("owner/project", [HEAD, "+refs/heads/main:refs/mergeability/base"])],
                )
                self.git.mergeability.assert_called_once_with("owner/project", HEAD, BASE)

    def test_head_already_fetched_as_an_ancestor_is_not_fetched_by_id(self):
        # The fork branch moved past the API's head; the fetch brought the head as an ancestor.
        self.row["head"]["repo"] = {"full_name": "writer/project"}
        self.fork["refs/heads/feature"] = OTHER
        self.served.discard(HEAD)
        fetch_branch = self.fetch_branch

        def with_ancestor(*args):
            fetch_branch(*args)
            self.objects.add(HEAD)

        self.git.fetch_branch.side_effect = with_ancestor
        self.assertEqual(self.resolve(), "CONFLICTING")
        self.git.fetch_refs.assert_called_once_with("owner/project", ["+refs/heads/main:refs/mergeability/base"])

    def test_unavailable_head_commit_after_missing_head_branch_leaves_no_authority(self):
        del self.remote["refs/heads/feature"]
        self.served.discard(HEAD)
        self.assertEqual(self.resolve(), "UNKNOWN")
        self.git.mergeability.assert_not_called()
        self.assertEqual(self.source._mergeability_cache, {})

    def test_ineligible_or_moved_head_never_fetches(self):
        for change in (
            {"state": "closed"},
            {"draft": True},
            {"head": {"sha": OTHER}},
            {"base": {"sha": BASE, "ref": "another-base"}},
        ):
            with self.subTest(change=change):
                row = copy.deepcopy(self.row)
                row.update(change)
                self.source.live_pull.side_effect = None
                self.source.live_pull.return_value = row
                self.assertEqual(self.resolve(), "UNKNOWN")
        self.factory.assert_not_called()

    def test_both_head_and_base_races_after_git_leave_no_authority(self):
        for side in ("head", "base"):
            with self.subTest(side=side):
                changed = copy.deepcopy(self.row)
                changed[side]["sha"] = OTHER
                self.source.live_pull.side_effect = [copy.deepcopy(self.row), changed]
                self.assertEqual(self.resolve(), "UNKNOWN")
                self.assertEqual(self.source._mergeability_cache, {})

    def test_fetched_base_mismatch_never_runs_merge_tree(self):
        self.remote["refs/heads/main"] = OTHER
        self.assertEqual(self.resolve(), "UNKNOWN")
        self.git.mergeability.assert_not_called()
        self.assertEqual(self.source._mergeability_cache, {})

    def test_unavailable_credentials_or_git_leave_no_cached_conflict(self):
        self.factory.side_effect = ValueError("credential unavailable")
        self.assertEqual(self.resolve(), "UNKNOWN")
        self.assertEqual(self.source._mergeability_cache, {})
        self.factory.side_effect = None
        self.fail_fetches.append(OSError("transport unavailable"))
        self.assertEqual(self.resolve(), "UNKNOWN")
        self.assertEqual(self.source._mergeability_cache, {})

    def test_busy_probe_store_does_not_block_a_survey(self):
        root = self.state / "mergeability"
        root.mkdir(mode=0o755)
        with (root / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.resolve(), "UNKNOWN")
        self.factory.assert_not_called()
        self.assertEqual(root.stat().st_mode & 0o777, 0o700)

    def test_inherited_git_directory_does_not_redirect_store_initialization(self):
        escape = self.state / "unexpected.git"
        with patch.dict(os.environ, GIT_DIR=str(escape)):
            self.assertEqual(self.resolve(), "CONFLICTING")
        self.assertFalse(escape.exists())
        self.assertTrue((self.state / "mergeability/objects.git/HEAD").is_file())


if __name__ == "__main__":
    unittest.main()
