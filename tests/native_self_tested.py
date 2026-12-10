#!/usr/bin/env python3
"""Native source transport exercises the common persistent self-tested worker flow."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import json
import multiprocessing
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import queue_forgejo_source as fixture
from tauceti_tools.forge import ForgeError

from tauceti_worker.forgejo_worker import ForgejoWorkerSource


class NativeSelfTested(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture.NativeSource()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        f = self.fixture
        f.api._token = "token"
        f.api.max_bytes = 1024 * 1024
        f.api.repository.return_value = dict(id=41, full_name=f.repository.name, archived=False)
        self.source = ForgejoWorkerSource(f.identity, f.api, token_file=f.clone / "token")
        self.live = dict(
            state="open",
            draft=False,
            base=dict(ref="main"),
            head=dict(sha="a" * 40, ref="feature"),
            user=dict(id=7, login="reviewer"),
            labels=[],
        )
        self.source.live_pull = Mock(side_effect=lambda n: self.live)

        def label(number, name):
            self.live["labels"] = [dict(name=name)]
            return True

        self.source.add_label = Mock(side_effect=label)

    def test_roadmap_branch_lookup_is_fresh_owner_bound_and_unambiguous(self):
        row = dict(number=1, headRefName="roadmap/x", headRepositoryOwner=dict(login="team"))
        self.source.reader.pulls = Mock(return_value=[row])
        self.assertEqual(self.source.pull_for_head("team", "roadmap/x"), 1)
        self.assertEqual(self.source.reader.pulls.call_args.kwargs, dict(state="open", head="roadmap/x"))
        self.assertIsNone(self.source.pull_for_head("other", "roadmap/x"))
        self.assertIsNone(self.source.pull_for_head("team", "roadmap/other"))
        self.source.reader.pulls.return_value = [row, {**row, "number": 2}]
        self.assertIsNone(self.source.pull_for_head("team", "roadmap/x"))
        self.source.reader.pulls.side_effect = ForgeError("outage", status=503)
        self.assertIsNone(self.source.pull_for_head("team", "roadmap/x"))
        self.assertEqual(self.source.reader.pulls.call_count, 5)

    def test_open_pr_numbers_come_from_the_issue_index_without_a_pull_listing(self):
        from tauceti_worker.github_transport import read_context

        pull = {"merged": False}
        self.source.api.pages = Mock(
            return_value=iter([[dict(number=3, pull_request=pull), dict(number=1, pull_request=pull)]])
        )
        self.source.reader.pulls = Mock(return_value=[dict(number=3, title="Proof")])
        with read_context(fresh=True, direct=True, retry=False):
            self.assertEqual(self.source.pr_list(["number"]), [dict(number=3), dict(number=1)])
            self.source.api.pages.assert_called_once_with(
                "repos/" + self.source.repository.name + "/issues?type=pulls&state=open"
            )
            self.source.reader.pulls.assert_not_called()
            # Other fields still come from the pull listing.
            self.assertEqual(self.source.pr_list(["number", "title"]), [dict(number=3, title="Proof")])
            self.source.api.pages.return_value = iter([[dict(number=2)]])
            with self.assertRaises(ForgeError):
                self.source.pr_list(["number"])

    def inventory_row(self, number, head="a" * 40):
        return {field: None for field in self.source.inventory_fields} | dict(number=number, headRefOid=head)

    def test_selected_state_refresh_replaces_one_shared_inventory_row(self):
        from tauceti_worker.source_survey import discovery_inventory

        self.source.shared_inventory = True
        listing = [self.inventory_row(3), self.inventory_row(1), self.inventory_row(2)]
        self.source.open_prs = Mock(side_effect=[listing, AssertionError("listing refetched")])
        fresh = self.inventory_row(1, "b" * 40) | dict(state="OPEN")
        self.source.pr_view = Mock(return_value=fresh)
        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=str(self.fixture.clone / "shared-reads")):
            self.assertEqual(discovery_inventory(self.source), listing)
            result = self.source.refresh_pr_state(1, "a" * 40)
            self.assertEqual((result["status"], result["data"]["headRefOid"]), ("ok", "b" * 40))
            self.source.pr_view.assert_called_once_with(1, [*self.source.inventory_fields, "state"], fresh=True)
            corrected = discovery_inventory(self.source)
            self.assertEqual([row["number"] for row in corrected], [3, 2, 1])
            self.assertEqual(corrected[2], self.inventory_row(1, "b" * 40))
            # A closed PR leaves the listing; still no listing refetch.
            self.source.pr_view.return_value = self.inventory_row(3) | dict(state="MERGED")
            self.source.refresh_pr_state(3, "a" * 40)
            self.assertEqual([row["number"] for row in discovery_inventory(self.source)], [2, 1])
        self.assertEqual(self.source.open_prs.call_count, 1)

    def test_selected_state_refresh_expires_shared_inventory_when_the_row_is_incomplete(self):
        from tauceti_worker.source_survey import discovery_inventory

        self.source.shared_inventory = True
        self.source.open_prs = Mock(side_effect=[[dict(number=1)], [dict(number=2)]])
        self.source.pr_view = Mock(side_effect=[None, dict(headRefOid="b" * 40)])
        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=str(self.fixture.clone / "shared-reads")):
            self.assertEqual(discovery_inventory(self.source), [dict(number=1)])
            self.assertEqual(discovery_inventory(self.source), [dict(number=1)])
            with patch("tauceti_worker.config.log") as log:
                result = self.source.refresh_pr_state(1, "a" * 40)
            log.assert_called_once_with(
                "source PR #1: expiring the shared open-PR listing: the fresh row is unavailable"
            )
            self.assertEqual(result["status"], "ok")
            self.source.pr_view.assert_called_with(1, ["headRefOid"], fresh=True)
            self.assertEqual(discovery_inventory(self.source), [dict(number=2)])

    def test_a_correction_during_a_slow_refresh_keeps_the_last_good_listing(self):
        """10 Dec 2026: a correction behind a refresh's lock expired the listing, emptying surveys."""
        from tauceti_worker import github_transport as transport
        from tauceti_worker import source_survey
        from tauceti_worker.source_identity import discovery_scope
        from tauceti_worker.source_survey import DISCOVERY_TTL, discovery_inventory, discovery_key

        self.source.shared_inventory = True
        listing = [self.inventory_row(3), self.inventory_row(2), self.inventory_row(1)]
        self.source.open_prs = Mock(side_effect=[listing, AssertionError("listing refetched")])
        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=str(self.fixture.clone / "shared-reads")):
            self.assertEqual(discovery_inventory(self.source), listing)
            epoch = transport.shared_generation(discovery_scope(self.source))
            lock = transport._shared_path(discovery_key(self.source), self.source.cache_namespace)
            started = time.monotonic()
            with (
                transport.locked(lock.with_suffix(".lock")),  # another worker's refresh is paging
                patch.object(source_survey, "DISCOVERY_LOCK_WAIT", 0.1),
                patch("tauceti_worker.github_transport.time.time", return_value=time.time() + DISCOVERY_TTL + 1),
            ):
                self.source.pr_view = Mock(return_value=self.inventory_row(2, "b" * 40) | dict(state="OPEN"))
                self.assertEqual(self.source.refresh_pr_state(2, "a" * 40)["status"], "ok")
                self.source.pr_view = Mock(return_value=self.inventory_row(3) | dict(state="CLOSED"))
                self.assertEqual(self.source.refresh_pr_state(3, "a" * 40)["status"], "ok")
                self.assertLess(time.monotonic() - started, 2, "the corrections never wait for the refresh")
                self.assertEqual(transport.shared_generation(discovery_scope(self.source)), epoch)
                fallback = {}
                self.assertEqual(
                    discovery_inventory(self.source, fallback=fallback),
                    [self.inventory_row(2, "b" * 40), self.inventory_row(1)],
                    "the last good listing still answers, corrected",
                )
                self.assertIn("age", fallback)
        self.assertEqual(self.source.open_prs.call_count, 1)

    def test_a_refresh_in_flight_never_overrides_a_later_correction(self):
        import threading

        from tauceti_worker import github_transport as transport
        from tauceti_worker.source_identity import discovery_scope
        from tauceti_worker.source_survey import DISCOVERY_TTL, discovery_inventory

        self.source.shared_inventory = True
        stale = [self.inventory_row(2), self.inventory_row(1)]
        paging, release = threading.Event(), threading.Event()

        def slow(**kwargs):
            if self.source.open_prs.call_count > 1:
                paging.set()
                release.wait(10)
            return list(stale)

        self.source.open_prs = Mock(side_effect=slow)
        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=str(self.fixture.clone / "shared-reads")):
            self.assertEqual(discovery_inventory(self.source), stale)
            epoch = transport.shared_generation(discovery_scope(self.source))
            later = time.time() + DISCOVERY_TTL + 1
            answers = {}
            with patch("tauceti_worker.github_transport.time.time", return_value=later):
                leader = threading.Thread(target=lambda: answers.setdefault("leader", discovery_inventory(self.source)))
                leader.start()
                self.assertTrue(paging.wait(10))
                # The refresh has read PR 2's old row; the PR is then corrected to its new head.
                self.source.pr_view = Mock(return_value=self.inventory_row(2, "b" * 40) | dict(state="OPEN"))
                self.assertEqual(self.source.refresh_pr_state(2, "a" * 40)["status"], "ok")
                release.set()
                leader.join(10)
                corrected = [self.inventory_row(2, "b" * 40), self.inventory_row(1)]
                self.assertEqual(answers["leader"], corrected, "the refresh's own answer carries the correction")
                self.assertEqual(discovery_inventory(self.source), corrected, "and so does the stored listing")
            self.assertEqual(transport.shared_generation(discovery_scope(self.source)), epoch)
            self.assertEqual(self.source.open_prs.call_count, 2)
            # A listing fetched after the correction supersedes it.
            stale[0] = self.inventory_row(2, "c" * 40)
            with patch("tauceti_worker.github_transport.time.time", return_value=later + DISCOVERY_TTL + 1):
                self.assertEqual(discovery_inventory(self.source), stale)
            with patch("tauceti_worker.github_transport.time.time", return_value=later + 2 * DISCOVERY_TTL + 2):
                self.assertEqual(discovery_inventory(self.source), stale)
        self.assertEqual(self.source.open_prs.call_count, 4)

    def test_a_correction_reaches_the_base_of_an_incremental_refresh(self):
        from tauceti_worker import github_transport as transport
        from tauceti_worker.source_survey import DISCOVERY_TTL, correct_discovery, discovery_key

        key, identity = discovery_key(self.source), self.source.cache_namespace
        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=str(self.fixture.clone / "shared-reads")):
            options = dict(identity=identity, ttl=DISCOVERY_TTL, keep_base=True, corrections=correct_discovery)
            rows = [dict(number=2), dict(number=1)]
            self.assertEqual(transport.shared_read(key, lambda: {"rows": rows}, **options), {"rows": rows})
            self.assertTrue(transport.correct_shared(key, "2", None, identity=identity))
            self.assertEqual(
                transport.stored_shared(key, identity=identity, corrections=correct_discovery),
                {"rows": [dict(number=1)]},
            )
            self.assertEqual(
                transport.stored_shared(key, identity=identity), {"rows": rows}, "the stored value is kept"
            )

    def test_shared_refill_bypasses_adapter_local_inventory(self):
        from tauceti_worker.github_transport import invalidate_shared
        from tauceti_worker.source_identity import discovery_scope
        from tauceti_worker.source_survey import discovery_inventory

        self.source.shared_inventory = True
        first, second = [dict(number=1)], [dict(number=2)]
        self.source.reader.pulls = Mock(side_effect=[first, second])
        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=str(self.fixture.clone / "shared-reads")):
            self.assertEqual(discovery_inventory(self.source), first)
            invalidate_shared(discovery_scope(self.source))
            self.assertEqual(discovery_inventory(self.source), second)
        self.assertEqual(self.source.reader.pulls.call_count, 2)

    def test_native_label_write_invalidates_shared_discovery(self):
        from tauceti_worker.github_transport import shared_generation
        from tauceti_worker.source_identity import discovery_scope

        self.source.shared_inventory = True
        scope = discovery_scope(self.source)
        with (
            patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=str(self.fixture.clone / "shared-reads")),
            patch.object(self.source, "validate_binding"),
            patch("tauceti_tools.forge_write.ForgejoWriter.edit") as edit,
        ):
            before = shared_generation(scope)
            ForgejoWorkerSource.add_label(self.source, 1, "self-tested")
            self.assertNotEqual(shared_generation(scope), before)
            edit.assert_called_once_with(self.source.repository, 1, pull=True, add_labels=["self-tested"])

    def test_advisory_metadata_shared_only_in_survey_context(self):
        from tauceti_worker.github_transport import read_context

        self.source.shared_inventory = True
        fetch = Mock(side_effect=lambda: [dict(number=fetch.call_count)])

        def read():
            return self.source._read("metadata", [1], fetch, number=1)

        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=str(self.fixture.clone / "shared-reads")):
            with read_context(advisory=True):
                self.assertEqual(read(), [dict(number=1)])
                with read_context(revision="observed"):
                    self.assertEqual(read(), [dict(number=2)])
                    self.assertEqual(read(), [dict(number=2)])
                self.assertEqual(read(), [dict(number=3)])
                with read_context(fresh=True):
                    self.assertEqual(read(), [dict(number=4)])
            # Execution cannot consume the shared discovery result.
            self.source.cache.invalidate()
            self.assertEqual(read(), [dict(number=5)])
        self.assertEqual(fetch.call_count, 5)

    def test_advisory_metadata_native_id_isolation(self):
        from tauceti_tools.ci_candidate import RepositoryIdentity

        from tauceti_worker.github_transport import read_context

        self.source.shared_inventory = True
        fetch = Mock(side_effect=lambda: [dict(number=fetch.call_count)])

        def read():
            return self.source._read("metadata", [1], fetch, number=1)

        with (
            patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=str(self.fixture.clone / "shared-reads")),
            read_context(advisory=True),
        ):
            self.assertEqual(read(), [dict(number=1)])
            self.assertEqual(read(), [dict(number=1)])
            self.source.identity = RepositoryIdentity(self.source.repository, 42)
            self.assertEqual(read(), [dict(number=2)])
            self.assertEqual(fetch.call_count, 2)

    def test_advisory_metadata_invalidation_and_binding_checks(self):
        from tauceti_worker.github_transport import read_context

        self.source.shared_inventory = True
        fetch = Mock(side_effect=lambda: [dict(number=fetch.call_count)])

        def read(number=1):
            return self.source._read("metadata", [number], fetch, number=number)

        with (
            patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=str(self.fixture.clone / "shared-reads")),
            read_context(advisory=True),
        ):
            self.assertEqual(read(), [dict(number=1)])
            self.source.invalidate(2)
            self.assertEqual(read(), [dict(number=1)])
            self.source.invalidate(1)
            self.assertEqual(read(), [dict(number=2)])
            self.source.invalidate()
            self.assertEqual(read(), [dict(number=3)])
            self.source.api._token = "changed"
            self.assertIsNone(read())
            self.assertEqual(fetch.call_count, 3)

    def test_advisory_metadata_expires_after_existing_ttl(self):
        from tauceti_worker.github_transport import read_context

        self.source.shared_inventory = True
        fetch = Mock(side_effect=lambda: [dict(number=fetch.call_count)])
        with (
            patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=str(self.fixture.clone / "shared-reads")),
            read_context(advisory=True),
        ):
            self.assertEqual(self.source._read("metadata", [1], fetch, number=1), [dict(number=1)])
            with patch("tauceti_worker.github_transport.time.time", return_value=time.time() + 16):
                self.assertEqual(self.source._read("metadata", [1], fetch, number=1), [dict(number=2)])

    def test_advisory_metadata_coalesces_real_adapters_across_processes(self):
        import fcntl

        from tauceti_worker import github_transport as transport

        self.source.shared_inventory = True
        directory = self.fixture.clone / "metadata-shared"
        directory.mkdir()
        start = multiprocessing.get_context("fork").Barrier(4)
        original = transport.locked

        def child():
            first = True

            @contextlib.contextmanager
            def synchronised(*args, **kwargs):
                nonlocal first
                if first:
                    first = False
                    start.wait(10)
                with original(*args, **kwargs):
                    yield

            def fetch():
                with (directory / "fetches").open("a") as f:
                    fcntl.flock(f, fcntl.LOCK_EX)
                    f.write("network\n")
                time.sleep(0.15)
                return [dict(id=1)]

            with (
                patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=str(directory)),
                patch.object(transport, "locked", side_effect=synchronised),
                transport.read_context(advisory=True),
            ):
                assert self.source._read("metadata", [1], fetch, number=1) == [dict(id=1)]

        children = [multiprocessing.get_context("fork").Process(target=child) for _ in range(4)]
        for process in children:
            process.start()
        try:
            for process in children:
                process.join(15)
                self.assertEqual(process.exitcode, 0)
        finally:
            for process in children:
                if process.is_alive():
                    process.terminate()
                process.join(10)
        self.assertEqual((directory / "fetches").read_text().splitlines(), ["network"])

    def test_nested_advisory_reads_do_not_restart_cached_observation_age(self):
        from tauceti_worker import github_transport as transport

        self.source.shared_inventory = True
        fetch = Mock(side_effect=lambda: [dict(number=fetch.call_count)])

        def inner():
            return self.source._read("inner", [1], fetch, number=1)

        def outer():
            self.assertFalse(transport.advisory_reads())
            self.assertTrue(transport.read_policy()[0])
            return inner()

        with (
            patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=str(self.fixture.clone / "shared-reads")),
            transport.read_context(advisory=True),
        ):
            self.assertEqual(inner(), [dict(number=1)])
            with patch("tauceti_worker.github_transport.time.time", return_value=time.time() + 10):
                self.assertEqual(self.source._read("outer", [1], outer, number=1), [dict(number=2)])
            self.assertTrue(transport.advisory_reads())
        self.assertFalse(transport.advisory_reads())

    def test_common_cleanup_bounds_histories_without_unlinking_locks_or_symlinks(self):
        from tauceti_worker.read_cache import prune_read_cache

        root = self.fixture.clone / "cache"
        namespace = root / ("a" * 64)
        namespace.mkdir(parents=True)
        old = namespace / ("1" * 64 + ".json")
        new = namespace / ("2" * 64 + ".json")
        old.write_text("old" * 20)
        new.write_text("new")
        os.utime(old, (1, 1))
        lock = old.with_suffix(".lock")
        lock.write_text("held lock inode")
        foreign = self.fixture.clone / "outbox.json"
        foreign.write_text("publication must survive")
        link = namespace / ("3" * 64 + ".json")
        link.symlink_to(foreign)
        prune_read_cache(root, max_files=1, max_bytes=50)
        self.assertFalse(old.exists())
        self.assertEqual(new.read_text(), "new")
        self.assertEqual(lock.read_text(), "held lock inode")
        self.assertTrue(link.is_symlink())
        self.assertEqual(foreign.read_text(), "publication must survive")

    def test_common_cleanup_is_amortized_and_cache_hits_keep_expiry(self):
        from tauceti_worker import github_transport as transport
        from tauceti_worker.source_identity import discovery_scope
        from tauceti_worker.source_survey import discovery_inventory

        self.source.shared_inventory = True
        self.source.open_prs = Mock(return_value=[dict(number=1)])
        with (
            patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=str(self.fixture.clone / "shared-reads")),
            patch("tauceti_worker.read_cache.prune_read_cache") as prune,
        ):
            discovery_inventory(self.source)
            cache_root = transport.root() / "cache"
            path = next((cache_root / self.source.cache_namespace).glob("*.json"))
            cached_at = json.loads(path.read_text())["time"]
            os.utime(path, (1, 1))
            discovery_inventory(self.source)
            self.assertGreater(path.stat().st_mtime, 1)
            self.assertEqual(json.loads(path.read_text())["time"], cached_at)
            transport.invalidate_shared(discovery_scope(self.source))
            discovery_inventory(self.source)
            self.assertEqual(prune.call_count, 1)
            os.utime(cache_root / ".pruned.json", (1, 1))
            transport.invalidate_shared(discovery_scope(self.source))
            discovery_inventory(self.source)
            self.assertEqual(prune.call_count, 2)

    def verified_roadmap_round(self):
        """A roadmap round that published `roadmap/x` with a matching complete receipt."""
        from types import SimpleNamespace

        from tauceti_worker import verification

        root, state = self.fixture.clone / "content", self.fixture.clone / "verification-state"
        (root / "TauCeti").mkdir(parents=True)

        def git(*args):
            return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()

        git("init", "-q", "-b", "main")
        git("config", "user.name", "test")
        git("config", "user.email", "test@example.com")
        (root / "TauCeti/A.lean").write_text("-- base\n")
        git("add", ".")
        git("commit", "-q", "-m", "base")
        base = git("rev-parse", "HEAD")
        git("remote", "add", "origin", self.source.repository.clone_url)
        git("update-ref", "refs/remotes/origin/main", base)
        (root / "TauCeti/A.lean").write_text("-- verified change\n")
        git("commit", "-q", "-am", "change")
        head = git("rev-parse", "HEAD")
        self.live["head"].update(sha=head, ref="roadmap/x")
        self.source.reader.pulls = Mock(
            return_value=[dict(number=1, headRefName="roadmap/x", headRepositoryOwner=dict(login="team"))]
        )
        project = self.fixture.clone / "project.toml"
        self.source.write_cli_configuration(project)
        inputs = dict(base=base, sources=verification.inventory(root, base))
        fingerprint = verification.digest(inputs)
        inputs_path = state / "inputs.json"
        inputs_path.parent.mkdir()
        inputs_path.write_text(json.dumps(inputs))
        receipt = state / "verification" / "run" / "receipt.json"
        receipt.parent.mkdir(parents=True)
        receipt.write_text(
            json.dumps(
                dict(
                    schema=verification.SCHEMA,
                    status="success",
                    requested_phases=list(verification.STAGES),
                    phases={name: dict(status="success") for name in verification.STAGES},
                    scope=dict(policy="ordinary"),
                    inputs=dict(path=str(inputs_path), sha256=fingerprint),
                    fingerprint=fingerprint,
                )
            )
        )
        worker = SimpleNamespace(gh=self.source, cfg=SimpleNamespace(checkout=root, state=state))
        candidate = SimpleNamespace(
            pr=None, progress=dict(published_branches={"roadmap/x": head}, published_owner="team")
        )
        return worker, candidate, head, project

    def label_round(self, worker, candidate, project):
        from tauceti_worker import self_tested_label

        with (
            patch.dict(os.environ, TAUCETI_SELF_TESTED="1", TAUCETI_SOURCE_GH_CONF=str(project)),
            patch("tauceti_worker.worker_sources.canonical_mathematics_source", return_value=True),
        ):
            os.environ.pop("TAUCETI_CONF", None)
            result = self_tested_label.label_round_pushes(worker, candidate, "roadmap", time.time() - 5)
            self.assertNotIn("TAUCETI_CONF", os.environ)
        return result

    def test_native_roadmap_receipt_through_persistent_label(self):
        worker, candidate, head, project = self.verified_roadmap_round()
        result = self.label_round(worker, candidate, project)
        self.assertEqual(result, [(1, f"labelled {head[:12]}: persistent self-tested label applied")])
        self.source.add_label.assert_called_once_with(1, "self-tested")

    def test_a_refused_native_label_edit_becomes_the_authors_comment_request(self):
        # A contributor fleet's account has no write on Forgejo's pull-requests unit, so the label edit
        # returns 403; the PR's author then asks the queue with a standalone `self-tested` comment.
        from tauceti_worker.source_identity import SourceActor

        worker, candidate, head, project = self.verified_roadmap_round()
        self.source.add_label = Mock(side_effect=ForgeError("Forgejo POST returned HTTP 403", status=403))
        author = SourceActor.from_native(self.source.repository.forge, dict(id=7, login="reviewer"))
        self.source.authenticated_actor = Mock(return_value=author)
        self.fixture.api.request = Mock(return_value=dict(id=99))
        self.source.issue_comments = Mock(return_value=[])
        requested = [(1, "requested: label edit refused, so a `self-tested` comment asks the queue to apply it")]
        self.assertEqual(self.label_round(worker, candidate, project), requested)
        self.fixture.api.request.assert_called_once_with(
            "POST", f"repos/{self.source.repo}/issues/1/comments", {"body": "self-tested"}
        )
        # Once refused, later rounds go straight to the request, and a pending one is not repeated.
        self.source.issue_comments = Mock(
            return_value=[dict(user=dict(id=7), body="self-tested", created_at=datetime.now(UTC).isoformat())]
        )
        self.assertEqual(self.label_round(worker, candidate, project), requested)
        self.source.add_label.assert_called_once()
        self.fixture.api.request.assert_called_once()
        # Another author's PR gets neither an edit nor a comment.
        self.live["user"] = dict(id=8, login="someone")
        self.fixture.api.request.reset_mock()
        self.assertEqual(
            self.label_round(worker, candidate, project),
            [(1, "not labelled: label edit refused and this account is not the PR author")],
        )
        self.fixture.api.request.assert_not_called()

    def test_native_checkout_separates_local_branch_from_remote_pr_branch(self):
        from tauceti_worker.source_cli import checkout

        row = dict(head=dict(sha="a" * 40, ref="remote/pr-branch", repo=dict(full_name="team/Math")))
        self.fixture.api.pull = Mock(return_value=row)
        with (
            patch("tauceti_worker.source_cli.subprocess.run") as run,
            patch("tauceti_worker.source_cli.subprocess.check_output", return_value="a" * 40 + "\n"),
        ):
            self.assertEqual(checkout(["1", "--force", "--branch", "tauceti/worker/pr-1"], self.source), 0)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertIn(["git", "checkout", "--force", "-B", "tauceti/worker/pr-1", "a" * 40], commands)
        self.assertIn(["git", "config", "branch.tauceti/worker/pr-1.merge", "refs/heads/remote/pr-branch"], commands)
        self.assertTrue(
            any(
                command[:2] == ["git", "fetch"] and command[-1] == "refs/heads/remote/pr-branch" for command in commands
            )
        )


class CanonicalSource(unittest.TestCase):
    def test_only_enrolled_native_content_repository_qualifies(self):
        from types import SimpleNamespace

        from tauceti_tools.ci_candidate import RepositoryIdentity
        from tauceti_tools.forge import Forge, RepositoryRef

        from tauceti_worker.agents import self_tested_guidance
        from tauceti_worker.self_tested_label import enabled

        with patch.dict(os.environ, TAUCETI_SELF_TESTED="1"):
            for origin, name, native_id, eligible in (
                ("https://git.taucetiproject.org", "TauCetiProject/TauCeti", 1, True),
                ("https://git.taucetiproject.org", "TauCetiProject/TauCeti", 2, False),
                ("https://elsewhere.example", "TauCetiProject/TauCeti", 1, False),
                ("https://git.taucetiproject.org", "Another/TauCeti", 1, False),
            ):
                repository = RepositoryRef(Forge("forgejo", origin), name)
                source = SimpleNamespace(repository=repository, identity=RepositoryIdentity(repository, native_id))
                with patch("tauceti_worker.worker_sources.current", return_value=source):
                    self.assertEqual(enabled() == "", eligible)
                    guidance = self_tested_guidance("ordinary")
                    self.assertEqual(bool(guidance), eligible)
                    # Forgejo has no triage permission to check: try the edit, and on 403 ask by comment.
                    if eligible:
                        self.assertIn("HTTP 403", guidance)
                        self.assertIn("--body self-tested", guidance)
                        self.assertNotIn(".permissions.triage", guidance)
                    self.assertFalse(self_tested_guidance("full-lint"))


def shared_discovery_child(directory, start=None, outcome="success", fallback=None):
    import fcntl

    from tauceti_tools.ci_candidate import RepositoryIdentity
    from tauceti_tools.forge import Forge, RepositoryRef

    from tauceti_worker import github_transport as transport
    from tauceti_worker.source_identity import discovery_scope
    from tauceti_worker.source_survey import discovery_inventory

    repository = RepositoryRef(Forge("forgejo", "https://example.test"), "team/project")

    def fetch(**kwargs):
        with (Path(directory) / "fetches").open("a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.seek(0)
            ordinal = len(f.read().splitlines()) + 1
            f.write("network\n")
        if outcome == "legacy-invalidate" and ordinal == 1:
            transport.invalidate()
        if outcome == "repeated-invalidate" or outcome == "invalidate" and ordinal == 1:
            transport.invalidate_shared(discovery_scope(source))
        if outcome == "exception":
            if ordinal == 1:
                time.sleep(0.15)
                raise OSError("network unavailable")
            else:
                fallback.wait(10)
        if outcome == "storage":
            fallback.wait(10)
        time.sleep(0.15)
        return None if outcome in {"unavailable", "legacy-unavailable"} else [dict(number=1)]

    source = SimpleNamespace(
        repository=repository,
        identity=RepositoryIdentity(repository, 1),
        cache_namespace="a" * 64,
        shared_inventory=True,
        inventory_fields=("number",),
        open_prs=fetch,
    )
    original = transport.locked
    first = True

    @contextlib.contextmanager
    def synchronised(*args, **kwargs):
        nonlocal first
        if start is not None and first:
            first = False
            start.wait(10)
        with original(*args, **kwargs):
            yield

    storage = (
        patch.object(transport, "atomic", side_effect=OSError("cache unavailable"))
        if outcome == "storage"
        else contextlib.nullcontext()
    )
    with patch.object(transport, "locked", side_effect=synchronised), storage:
        try:
            if outcome.startswith("legacy-"):
                attempts = []

                def fetch_with_side_effect():
                    attempts.append("attempted")
                    return fetch()

                value = transport.shared_read(
                    ["legacy-identity"],
                    fetch_with_side_effect,
                    identity=source.cache_namespace,
                    ttl=0 if outcome == "legacy-unavailable" else 60,
                )
                if value is None:
                    assert attempts == ["attempted"], "identity failure must retain caller's attempt evidence"
            else:
                value = discovery_inventory(source)
        except OSError:
            assert outcome == "exception"
        else:
            if outcome == "repeated-invalidate":
                assert value is None or value == [dict(number=1)]
            else:
                assert value == (None if outcome in {"unavailable", "legacy-unavailable"} else [dict(number=1)])


class SharedDiscovery(unittest.TestCase):
    def setUp(self):
        from tauceti_tools.ci_candidate import RepositoryIdentity
        from tauceti_tools.forge import Forge, RepositoryRef

        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        env = patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=self.directory.name, TAUCETI_GITHUB_CACHE_BYPASS="0")
        env.start()
        self.addCleanup(env.stop)
        repository = RepositoryRef(Forge("forgejo", "https://example.test"), "team/project")
        self.source = SimpleNamespace(
            repository=repository,
            identity=RepositoryIdentity(repository, 1),
            cache_namespace="a" * 64,
            shared_inventory=True,
            inventory_fields=("number",),
            open_prs=Mock(side_effect=lambda **kw: [dict(number=self.source.open_prs.call_count)]),
        )

    def read(self, **kwargs):
        from tauceti_worker.source_survey import discovery_inventory

        return discovery_inventory(self.source, **kwargs)

    def test_shared_read_and_caller_mutation(self):
        value = self.read()
        value[0]["number"] = 999
        self.assertEqual(self.read(), [dict(number=1)])
        self.assertEqual(self.source.open_prs.call_count, 1)
        path = next((Path(self.directory.name) / "cache" / self.source.cache_namespace).glob("*.json"))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        path.write_text("invalid JSON")
        self.assertEqual(self.read(), [dict(number=2)])

    def test_explicit_target_and_fresh_context_bypass_shared_discovery(self):
        from tauceti_worker import github_transport as transport

        self.assertEqual(self.read(), [dict(number=1)])
        self.assertEqual(self.read(numbers={1}), [dict(number=2)])
        with transport.read_context(fresh=True):
            self.assertEqual(self.read(), [dict(number=3)])
        self.assertEqual(self.read(), [dict(number=1)])
        self.source.shared_inventory = False
        self.assertEqual(self.read(), [dict(number=4)])

    def test_credential_repository_native_id_and_revision_isolation(self):
        from tauceti_tools.ci_candidate import RepositoryIdentity
        from tauceti_tools.forge import RepositoryRef

        from tauceti_worker import github_transport as transport

        self.assertEqual(self.read(), [dict(number=1)])
        self.source.cache_namespace = "b" * 64
        self.assertEqual(self.read(), [dict(number=2)])
        self.source.repository = RepositoryRef(self.source.repository.forge, "other/project")
        self.assertEqual(self.read(), [dict(number=3)])
        self.source.identity = RepositoryIdentity(self.source.repository, 2)
        self.assertEqual(self.read(), [dict(number=4)])
        with transport.read_context(revision="new-observation"):
            self.assertEqual(self.read(), [dict(number=5)])
        self.source.inventory_fields = ("number", "title")
        self.assertEqual(self.read(), [dict(number=6)])

    def test_only_qualified_source_invalidation_expires_discovery(self):
        from tauceti_worker import github_transport as transport
        from tauceti_worker.source_identity import discovery_scope

        self.assertEqual(self.read(), [dict(number=1)])
        transport.invalidate()
        self.assertEqual(self.read(), [dict(number=1)])
        transport.invalidate_shared(discovery_scope(self.source))
        self.assertEqual(self.read(), [dict(number=2)])

    def test_expiry_and_unavailable_reads_are_not_reused(self):
        from tauceti_worker.source_survey import DISCOVERY_FAILURE_BACKOFF, DISCOVERY_TTL

        now = time.time()
        self.assertEqual(self.read(), [dict(number=1)])
        with patch("tauceti_worker.github_transport.time.time", return_value=now + DISCOVERY_TTL + 1):
            self.assertEqual(self.read(), [dict(number=2)])
        self.source.cache_namespace = "c" * 64
        self.source.open_prs.side_effect = [None, [dict(number=3)]]
        self.assertIsNone(self.read())
        self.assertIsNone(self.read(), "the host backs off after a failed listing")
        self.assertEqual(self.source.open_prs.call_count, 3)
        with patch("tauceti_worker.github_transport.time.time", return_value=time.time() + DISCOVERY_FAILURE_BACKOFF):
            self.assertEqual(self.read(), [dict(number=3)])

    def test_an_expired_wait_behind_a_running_leader_is_unavailable_not_a_second_fetch(self):
        from tauceti_worker import github_transport as transport

        key, identity = ["listing"], self.source.cache_namespace
        fetch = Mock(return_value=[dict(number=1)])
        with transport.locked(transport._shared_path(key, identity).with_suffix(".lock")):
            self.assertIsNone(
                transport.shared_read(key, fetch, identity=identity, lock_timeout=0.1, coalesce_failures=True)
            )
            fetch.assert_not_called()
            # Without coalescing, a caller still makes its own fetch, as before.
            self.assertEqual(transport.shared_read(key, fetch, identity=identity, lock_timeout=0.1), [dict(number=1)])
        self.assertEqual(fetch.call_count, 1)

    def test_a_wait_behind_a_slow_refresh_takes_the_last_good_listing(self):
        from tauceti_worker import forgejo_reads, source_survey
        from tauceti_worker import github_transport as transport
        from tauceti_worker.source_survey import DISCOVERY_TTL, discovery_key

        # Waiters give up after a minute, long before a refresh may, rather than block their rounds.
        self.assertLess(source_survey.DISCOVERY_LOCK_WAIT, forgejo_reads.LISTING_BUDGET)
        with patch.object(transport, "shared_read", wraps=transport.shared_read) as shared_read:
            self.assertEqual(self.read(), [dict(number=1)])
        self.assertEqual(shared_read.call_args.kwargs["lock_timeout"], 60)
        lock = transport._shared_path(discovery_key(self.source), self.source.cache_namespace).with_suffix(".lock")
        with (
            transport.locked(lock),  # another worker's refresh is running
            patch.object(source_survey, "DISCOVERY_LOCK_WAIT", 0.1),
            patch("tauceti_worker.github_transport.time.time", return_value=time.time() + DISCOVERY_TTL + 1),
        ):
            fallback = {}
            self.assertEqual(self.read(fallback=fallback), [dict(number=1)])
            self.assertIn("age", fallback)
        self.assertEqual(self.source.open_prs.call_count, 1, "and starts no listing of its own")

    def test_a_listing_invalidated_while_it_was_fetched_is_a_base_but_never_an_answer(self):
        from tauceti_worker import github_transport as transport
        from tauceti_worker.source_identity import discovery_scope

        bases = []

        def inventory(previous):
            bases.append(previous)
            if len(bases) == 1:
                transport.invalidate_shared(discovery_scope(self.source))  # a write during the listing
            return {"rows": [dict(number=len(bases))], "since": 1.0, "sweep": len(bases)}

        self.source = type("Source", (SimpleNamespace,), {"inventory": lambda _, previous: inventory(previous)})(
            **vars(self.source)
        )
        self.assertEqual(self.read(), [dict(number=1)], "the caller still gets its own listing")
        self.assertEqual(self.read(), [dict(number=2)], "the next read does not answer from it")
        self.assertEqual([base and base["sweep"] for base in bases], [None, 1], "but refreshes it")
        self.assertEqual(self.read(), [dict(number=2)])

    def test_an_expired_or_invalidated_listing_is_refreshed_from_the_stored_one(self):
        from tauceti_worker import github_transport as transport
        from tauceti_worker.source_identity import discovery_scope
        from tauceti_worker.source_survey import DISCOVERY_TTL

        bases = []

        def inventory(previous):
            bases.append(previous)
            return {"rows": [dict(number=len(bases))], "since": 1.0, "sweep": len(bases)}

        self.source = type("Source", (SimpleNamespace,), {"inventory": lambda _, previous: inventory(previous)})(
            **vars(self.source)
        )
        self.assertEqual(self.read(), [dict(number=1)])
        self.assertEqual(self.read(), [dict(number=1)], "a current listing is shared as before")
        transport.invalidate_shared(discovery_scope(self.source))
        self.assertEqual(self.read(), [dict(number=2)])
        with patch("tauceti_worker.github_transport.time.time", return_value=time.time() + DISCOVERY_TTL + 1):
            self.assertEqual(self.read(), [dict(number=3)])
        with transport.read_context(fresh=True):
            self.assertEqual(self.read(), [dict(number=4)])
        self.assertEqual(
            [base and base["sweep"] for base in bases], [None, 1, 2, None], "a fresh read lists without a base"
        )
        self.source.open_prs.assert_not_called()

    def worker(self, **changes):
        """Another worker on the host: its own source adapter on the same repository and credential."""
        return SimpleNamespace(**{**vars(self.source), **changes})

    def test_a_hosts_workers_share_one_listing_within_its_freshness_window(self):
        from tauceti_worker.source_survey import DISCOVERY_TTL, discovery_inventory

        now = time.time()
        with patch("tauceti_worker.github_transport.time.time", return_value=now):
            for _ in range(20):
                self.assertEqual(discovery_inventory(self.worker()), [dict(number=1)])
        with patch("tauceti_worker.github_transport.time.time", return_value=now + DISCOVERY_TTL - 1):
            for _ in range(20):
                self.assertEqual(discovery_inventory(self.worker()), [dict(number=1)])
        self.assertEqual(self.source.open_prs.call_count, 1)
        with patch("tauceti_worker.github_transport.time.time", return_value=now + DISCOVERY_TTL + 1):
            for _ in range(20):
                self.assertEqual(discovery_inventory(self.worker()), [dict(number=2)])
        self.assertEqual(self.source.open_prs.call_count, 2)

    def test_a_failed_refresh_answers_with_the_last_good_listing_for_a_bounded_time(self):
        from tauceti_worker import github_transport as transport
        from tauceti_worker.source_survey import (
            DISCOVERY_FAILURE_BACKOFF,
            DISCOVERY_STALE_LIMIT,
            DISCOVERY_TTL,
            discovery_inventory,
        )

        now = time.time()
        self.source.open_prs.side_effect = [[dict(number=1)]] + [None] * 20

        def at(offset, workers=5):
            with patch("tauceti_worker.github_transport.time.time", return_value=now + offset):
                answers = []
                for _ in range(workers):
                    with transport.read_context():
                        answers.append(discovery_inventory(self.worker()))
                        # A reused listing never reads as a fresh observation.
                        if answers[-1] == [dict(number=1)] and offset > 0:
                            self.assertTrue(transport.cache_hit())
                return answers

        self.assertEqual(at(0, 1), [[dict(number=1)]])
        # The refresh fails: that worker and the host's others answer with the last good listing,
        # and only one of them asked the server.
        self.assertEqual(at(DISCOVERY_TTL + 1), [[dict(number=1)]] * 5)
        self.assertEqual(self.source.open_prs.call_count, 2)
        # Once the backoff ends, one worker tries again; the rest wait out the new backoff.
        self.assertEqual(at(DISCOVERY_TTL + 1 + DISCOVERY_FAILURE_BACKOFF), [[dict(number=1)]] * 5)
        self.assertEqual(self.source.open_prs.call_count, 3)
        # Past the staleness bound the listing is unavailable, never zero PRs, and still backs off.
        with patch("tauceti_worker.config.log") as log:
            self.assertEqual(at(DISCOVERY_STALE_LIMIT + 1), [None] * 5)
        self.assertIn(f"refused as a fallback: it is {DISCOVERY_STALE_LIMIT + 1}s old", log.call_args.args[0])
        self.assertEqual(self.source.open_prs.call_count, 4)
        # A successful refresh ends the backoff for everyone.
        self.source.open_prs.side_effect = [[dict(number=2)]]
        self.assertEqual(at(DISCOVERY_STALE_LIMIT + 1 + DISCOVERY_FAILURE_BACKOFF), [[dict(number=2)]] * 5)
        self.assertEqual(self.source.open_prs.call_count, 5)

    def test_fresh_and_targeted_reads_still_list_while_the_host_backs_off(self):
        from tauceti_worker import github_transport as transport
        from tauceti_worker.source_survey import DISCOVERY_TTL

        later = time.time() + DISCOVERY_TTL + 1
        self.assertEqual(self.read(), [dict(number=1)])
        self.source.open_prs.side_effect = [None, [dict(number=3)], [dict(number=4)], None]
        with patch("tauceti_worker.github_transport.time.time", return_value=later):
            fallback = {}
            self.assertEqual(self.read(fallback=fallback), [dict(number=1)], "the last good listing answers")
            self.assertAlmostEqual(fallback["age"], DISCOVERY_TTL + 1, delta=1, msg="and says how old it is")
            self.assertEqual(self.source.open_prs.call_count, 2)
            with transport.read_context(fresh=True):
                self.assertEqual(self.read(), [dict(number=3)], "a fresh read lists, backoff or not")
            self.assertEqual(self.read(numbers={3}), [dict(number=4)], "and so does an explicit target")
            with transport.read_context(fresh=True):
                fallback = {}
                self.assertIsNone(self.read(fallback=fallback), "and is never answered by a stale listing")
                self.assertEqual(fallback, {})
            self.assertEqual(self.read(), [dict(number=1)])
        self.assertEqual(self.source.open_prs.call_count, 5)

    def test_a_write_since_the_last_good_listing_refuses_it_as_a_fallback(self):
        from tauceti_worker import github_transport as transport
        from tauceti_worker.source_identity import discovery_scope

        self.assertEqual(self.read(), [dict(number=1)])
        transport.invalidate_shared(discovery_scope(self.source))  # a write; the next read refreshes
        self.source.open_prs.side_effect = [None]
        fallback = {}
        with patch("tauceti_worker.config.log") as log:
            self.assertIsNone(self.read(fallback=fallback), "pre-write rows never answer after a failed refresh")
        self.assertIn("refused as a fallback: its generation was invalidated", log.call_args.args[0])
        self.assertEqual(fallback, {})
        self.assertIsNone(self.read(), "nor while the host backs off")
        self.assertEqual(self.source.open_prs.call_count, 2)

    def test_an_expired_wait_answers_a_just_published_listing_as_current(self):
        from tauceti_worker import github_transport as transport

        key, identity = ["listing"], self.source.cache_namespace
        fetch = Mock(return_value=[dict(number=1)])
        self.assertEqual(transport.shared_read(key, fetch, identity=identity, ttl=60), [dict(number=1)])
        with transport.locked(transport._shared_path(key, identity).with_suffix(".lock")):
            fallback = {}
            value = transport.shared_read(
                key,
                fetch,
                identity=identity,
                ttl=60,
                lock_timeout=0.1,
                coalesce_failures=True,
                stale_for=600,
                fallback=fallback,
            )
        self.assertEqual(value, [dict(number=1)])
        self.assertEqual(fallback, {}, "a current entry is not a fallback")
        self.assertEqual(fetch.call_count, 1)

    def test_a_listing_a_write_invalidated_in_flight_is_never_a_fallback(self):
        from tauceti_worker import github_transport as transport
        from tauceti_worker.source_identity import discovery_scope
        from tauceti_worker.source_survey import DISCOVERY_TTL

        results = iter([{"rows": [dict(number=1)], "since": 1.0, "sweep": 1}, None])

        def inventory(previous):
            value = next(results)
            if value is not None:
                transport.invalidate_shared(discovery_scope(self.source))  # a write during the listing
            return value

        self.source = type("Source", (SimpleNamespace,), {"inventory": lambda _, previous: inventory(previous)})(
            **vars(self.source)
        )
        self.assertEqual(self.read(), [dict(number=1)], "the caller still gets its own listing")
        with patch("tauceti_worker.github_transport.time.time", return_value=time.time() + DISCOVERY_TTL + 1):
            self.assertIsNone(self.read(), "but the stored base answers no one when the refresh fails")

    def test_a_caller_arriving_after_a_failure_never_lists_again(self):
        """A listing fails while one worker waits on the lock and another has not yet asked."""
        import threading

        from tauceti_worker import github_transport as transport
        from tauceti_worker.source_identity import discovery_scope

        self.source.open_prs.side_effect = None
        self.source.open_prs.return_value = [dict(number=1)]
        self.assertEqual(self.read(), [dict(number=1)])
        transport.invalidate_shared(discovery_scope(self.source))  # nothing current is stored
        listing, release = threading.Event(), threading.Event()

        def failing(**kwargs):
            listing.set()
            release.wait(10)
            return None

        self.source.open_prs.side_effect = failing
        answers = {}
        leader = threading.Thread(target=lambda: answers.setdefault("leader", self.read()))
        leader.start()
        self.assertTrue(listing.wait(10))  # the leader holds the inventory lock, listing
        waiter = threading.Thread(target=lambda: answers.setdefault("waiter", self.read()))
        waiter.start()
        time.sleep(0.2)  # the waiter is blocked on the lock
        release.set()
        leader.join(10)
        waiter.join(10)
        answers["late"] = self.read()  # asks only after the failure was recorded
        self.assertEqual(answers, dict(leader=None, waiter=None, late=None))
        self.assertEqual(self.source.open_prs.call_count, 2, "only the leader listed")

    def concurrent(self, outcome="success"):
        context = multiprocessing.get_context("fork")
        start, fallback = context.Barrier(4), context.Barrier(4 if outcome == "storage" else 3)
        children = [
            context.Process(target=shared_discovery_child, args=(self.directory.name, start, outcome, fallback))
            for _ in range(4)
        ]
        for child in children:
            child.start()

        def reap():
            for child in children:
                if child.is_alive():
                    child.terminate()
            for child in children:
                child.join(10)

        self.addCleanup(reap)
        for child in children:
            child.join(15)
            self.assertEqual(child.exitcode, 0)
        return (Path(self.directory.name) / "fetches").read_text().splitlines()

    def test_default_failed_identity_reads_preserve_each_callers_fetch_side_effects(self):
        self.assertEqual(self.concurrent("legacy-unavailable"), ["network"] * 4)

    def test_default_generation_change_refetches_once_then_shares(self):
        self.assertEqual(self.concurrent("legacy-invalidate"), ["network"] * 2)

    def test_concurrent_processes_fetch_once(self):
        self.assertEqual(self.concurrent(), ["network"])

    def test_concurrent_unavailable_read_is_coalesced_without_caching_failure(self):
        from tauceti_worker.source_survey import DISCOVERY_FAILURE_BACKOFF

        self.assertEqual(self.concurrent("unavailable"), ["network"])
        self.assertIsNone(self.read(), "the host backs off after the failed listing")
        self.source.open_prs.assert_not_called()
        with patch("tauceti_worker.github_transport.time.time", return_value=time.time() + DISCOVERY_FAILURE_BACKOFF):
            self.assertEqual(self.read(), [dict(number=1)])
        self.assertEqual(self.source.open_prs.call_count, 1)

    def test_generation_change_refetches_once_then_shares_under_lock(self):
        self.assertEqual(self.concurrent("invalidate"), ["network"] * 2)

    def test_repeated_invalidation_bounds_cohort_to_two_fetches(self):
        self.assertEqual(self.concurrent("repeated-invalidate"), ["network"] * 2)
        # Rejected inventories never poison subsequent requests.
        self.assertEqual(self.read(), [dict(number=1)])
        self.assertEqual(self.source.open_prs.call_count, 1)

    def test_fetch_exception_retries_waiters_outside_the_lock(self):
        self.assertEqual(self.concurrent("exception"), ["network"] * 4)

    def test_unavailable_storage_does_not_serialize_network_fetches(self):
        self.assertEqual(self.concurrent("storage"), ["network"] * 4)


if __name__ == "__main__":
    unittest.main()
