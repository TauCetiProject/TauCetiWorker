#!/usr/bin/env python3
"""Shared-state races, coverage validation, retry publication and phase integration."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tauceti_worker import overlaps, work_units
from tauceti_worker.cli import build_parser, raise_on_untargetable_tasks
from tauceti_worker.config import Die, NoProgress
from tauceti_worker.constants import KIND_KEYS
from tauceti_worker.overlap_state import CURSOR_REF, Lease, State, environment, git
from tauceti_worker.survey import Candidate, Survey
from tauceti_worker.transcript import AgentTranscriptRenderer


class CacheTests(unittest.TestCase):
    def test_fresh_read_and_credential_boundary(self):
        from tauceti_worker import overlap_support as support

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"TAUCETI_GITHUB_SHARED_DIR": tmp, "GH_TOKEN": "alice"}),
        ):
            values = iter([1, 2, 3, 4])

            def fetch():
                return next(values)

            self.assertEqual(support.shared_read(["cursor"], fetch), 1)
            self.assertEqual(support.shared_read(["cursor"], fetch), 1)
            with support.read_context(fresh=True):
                self.assertEqual(support.shared_read(["cursor"], fetch), 2)
            with patch.dict(os.environ, {"GH_TOKEN": "bob"}):
                self.assertEqual(support.shared_read(["cursor"], fetch), 3)
            support.invalidate()
            self.assertEqual(support.shared_read(["cursor"], fetch), 4)

    def test_failed_and_invalidated_reads_are_not_cached(self):
        from tauceti_worker import overlap_support as support

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"TAUCETI_GITHUB_SHARED_DIR": tmp, "GH_TOKEN": "alice"}),
        ):

            def fail():
                raise Die("incomplete inventory")

            with self.assertRaises(Die):
                support.shared_read(["inventory"], fail)

            def concurrent_write():
                support.invalidate()
                return [1]

            self.assertEqual(support.shared_read(["inventory"], concurrent_write), [1])
            self.assertEqual(support.shared_read(["inventory"], lambda: [2]), [2])

    def test_failed_snapshot_clone_retries_and_repairs_legacy_partial(self):
        from tauceti_worker import overlap_support as support

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"TAUCETI_GITHUB_SHARED_DIR": tmp}):
            fixture = Path(tmp) / "source"
            fixture.mkdir()
            git("init", fixture)
            (fixture / "lake-manifest.json").write_text('{"packages": []}')
            git("add", ".", cwd=fixture)
            with environment(
                {
                    "GIT_AUTHOR_NAME": "test",
                    "GIT_AUTHOR_EMAIL": "test@invalid",
                    "GIT_COMMITTER_NAME": "test",
                    "GIT_COMMITTER_EMAIL": "test@invalid",
                }
            ):
                git("commit", "-m", "fixture", cwd=fixture)
            sha = git("rev-parse", "HEAD", cwd=fixture).stdout.strip()
            runner = support._git
            attempts = []

            def clone_failure(*args):
                args = list(args)
                if "https://github.com/TauCetiProject/TauCeti" in args:
                    args[args.index("https://github.com/TauCetiProject/TauCeti")] = fixture
                if args[:1] == ["clone"] and "--branch=snapshot" in args:
                    attempts.append(Path(args[-1]))
                    if len(attempts) == 1:
                        Path(args[-1]).mkdir()
                        (Path(args[-1]) / "partial").write_text("interrupted clone")
                        return subprocess.CompletedProcess(args, 1, "", "clone failed")
                return runner(*args)

            with patch.object(support, "_git", side_effect=clone_failure):
                self.assertIsNone(support.snapshot("TauCetiProject/TauCeti", ttl=3600))
                self.assertFalse(attempts[0].exists())
                target = support.snapshot("TauCetiProject/TauCeti", ttl=3600)
                self.assertEqual(git("rev-parse", "HEAD", cwd=target).stdout.strip(), sha)
                # Existing partial legacy caches must not pass the target-exists test.
                support._remove_snapshot(target)
                target.mkdir()
                (target / "partial").write_text("legacy failed clone")
                self.assertEqual(support.snapshot("TauCetiProject/TauCeti", ttl=3600), target)
                self.assertTrue((target / "lake-manifest.json").is_file())
                self.assertEqual(len(attempts), 3)

    def test_failed_refresh_keeps_latest_successful_snapshot(self):
        from tauceti_worker import overlap_support as support

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"TAUCETI_GITHUB_SHARED_DIR": tmp}):
            fixture = Path(tmp) / "source"
            fixture.mkdir()
            git("init", fixture)
            (fixture / "lake-manifest.json").write_text('{"packages": []}')
            git("add", ".", cwd=fixture)
            identity = {
                "GIT_AUTHOR_NAME": "test",
                "GIT_AUTHOR_EMAIL": "test@invalid",
                "GIT_COMMITTER_NAME": "test",
                "GIT_COMMITTER_EMAIL": "test@invalid",
            }
            with environment(identity):
                git("commit", "-m", "A", cwd=fixture)
            runner = support._git
            fail_refresh = False

            def scripted(*args):
                args = list(args)
                if "https://github.com/TauCetiProject/TauCeti" in args:
                    args[args.index("https://github.com/TauCetiProject/TauCeti")] = fixture
                if "fetch" in args and fail_refresh:
                    return subprocess.CompletedProcess(args, 1, "", "network unavailable")
                return runner(*args)

            with patch.object(support, "_git", side_effect=scripted):
                first = support.snapshot("TauCetiProject/TauCeti", ttl=0)
                (fixture / "additional.lean").write_text("-- commit B")
                git("add", ".", cwd=fixture)
                with environment(identity):
                    git("commit", "-m", "B", cwd=fixture)
                latest = support.snapshot("TauCetiProject/TauCeti", ttl=0)
                self.assertNotEqual(first, latest)
                state_path = next((Path(tmp) / "overlap" / "repositories").glob("*/state.json"))
                last_success = state_path.read_text()
                fail_refresh = True
                self.assertEqual(support.snapshot("TauCetiProject/TauCeti", ttl=0), latest)
                self.assertEqual(state_path.read_text(), last_success)
                state_path.unlink()
                self.assertIsNone(support.snapshot("TauCetiProject/TauCeti", ttl=0))

    def test_ambiguous_secondary_write_is_not_replayed(self):
        from tauceti_worker import github

        result = subprocess.CompletedProcess([], 1, "", "You have exceeded a secondary rate limit")
        with patch.object(github, "run", return_value=result) as run, patch.object(github.time, "sleep") as sleep:
            self.assertEqual(github.gh_run(["gh", "api", "--method", "POST", "repos/a/b/issues"]).returncode, 1)
            self.assertEqual(run.call_count, 1)
            sleep.assert_not_called()

    def test_snapshot_prune_age_comes_from_the_environment(self):
        from tauceti_worker import overlap_support as support

        self.assertEqual(support.snapshot_prune_age(), support.SNAPSHOT_PRUNE_AGE)
        with patch.dict(os.environ, {"TAUCETI_OVERLAP_SNAPSHOT_PRUNE_HOURS": "4"}):
            self.assertEqual(support.snapshot_prune_age(), 4 * 3600)
        with patch.dict(os.environ, {"TAUCETI_OVERLAP_SNAPSHOT_PRUNE_HOURS": "0"}):
            self.assertEqual(support.snapshot_prune_age(), 0)
        for bad in ("-1", "nan", "soon"):
            with patch.dict(os.environ, {"TAUCETI_OVERLAP_SNAPSHOT_PRUNE_HOURS": bad}):
                self.assertEqual(support.snapshot_prune_age(), support.SNAPSHOT_PRUNE_AGE)

    def test_unpinned_snapshots_obey_the_configured_prune_age(self):
        from tauceti_worker import overlap_support as support

        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            keep = parent / ("a" * 40)
            old = parent / ("b" * 40)
            fresh = parent / ("c" * 40)
            for path in (keep, old, fresh):
                path.mkdir()
                (path / "file").write_text("x")
            now = time.time()
            os.utime(keep, (now - 5 * 3600, now - 5 * 3600))
            os.utime(old, (now - 5 * 3600, now - 5 * 3600))
            os.utime(fresh, (now - 3600, now - 3600))
            with patch.dict(os.environ, {"TAUCETI_OVERLAP_SNAPSHOT_PRUNE_HOURS": "4"}):
                support._prune_unpinned_snapshots(parent, {keep.name}, now=now)
            self.assertTrue(keep.exists())
            self.assertFalse(old.exists())
            self.assertTrue(fresh.exists())


class SourceTreeTests(unittest.TestCase):
    def test_idle_pinned_trees_are_collected_but_never_the_current_or_a_locked_one(self):
        import fcntl

        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            now = 10_000_000.0
            current, idle, recent, held = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
            stale_temporary = parent / ("e" * 40 + "-123")
            for name in (current, idle, recent, held):
                (parent / name / "Mathlib").mkdir(parents=True)
            (stale_temporary / "Mathlib").mkdir(parents=True)
            (parent / "unrelated").mkdir()
            old = now - overlaps.SOURCES_IDLE - 1
            for path in (parent / current, parent / idle, parent / held, stale_temporary, parent / "unrelated"):
                os.utime(path, (old, old))
            os.utime(parent / recent, (now, now))
            with open(parent / (held + ".lock"), "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                removed = overlaps.collect_sources(parent, parent / current, now=now)
            self.assertEqual(sorted(p.name for p in removed), sorted([idle, stale_temporary.name]))
            self.assertEqual(
                sorted(p.name for p in parent.iterdir() if p.suffix != ".lock"),
                sorted([current, recent, held, "unrelated"]),
            )


class StateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        remote = self.root / "remote.git"
        git("init", "--bare", remote)
        self.a = State(self.root / "a.git", url=str(remote))
        self.b = State(self.root / "b.git", url=str(remote))

    def tearDown(self):
        self.tmp.cleanup()

    def test_create_only_and_stale_update(self):
        self.assertTrue(self.a.advance("", "a" * 40))
        self.assertFalse(self.b.advance("", "b" * 40))
        old, _ = self.a.cursor()
        self.assertEqual(self.b.cursor(), self.a.cursor())
        self.assertTrue(self.b.advance(old, "b" * 40))
        self.assertFalse(self.a.advance(old, "c" * 40))
        self.assertEqual(self.a.cursor()[1], "b" * 40)

    def test_account_and_run_distinct_leases(self):
        a = Lease(self.a, "mathlib-overlap-scan", "alice", "worker1")
        b = Lease(self.b, "mathlib-overlap-scan", "bob", "worker1")
        again = Lease(self.a, "mathlib-overlap-scan", "alice", "worker1")
        self.assertNotEqual(a.owner, again.owner)
        self.assertTrue(a.acquire())
        self.assertFalse(b.acquire())
        self.assertFalse(again.acquire())
        a.release()
        self.assertTrue(b.acquire())
        b.require()
        b.release()

    def test_takeover_cannot_publish_or_release_peer(self):
        a = Lease(self.a, "scan", "alice", "worker1")
        b = Lease(self.b, "scan", "bob", "worker1")
        self.assertTrue(a.acquire())
        oid, payload = self.a.read(a.ref)
        payload["expires_at"] = 0
        self.a.cas(a.ref, oid, payload)
        self.assertTrue(b.acquire())
        with self.assertRaises(Die):
            a.require()
        a.release()
        b.require()
        b.release()

    def test_unacquired_lease_has_no_remote_cleanup(self):
        held = Lease(self.a, "scan", "alice", "test")
        self.assertTrue(held.acquire())
        other = Lease(self.b, "scan", "bob", "test")
        with patch.object(self.b, "read", wraps=self.b.read) as read:
            with other as lease:
                self.assertIsNone(lease)
            self.assertEqual(read.call_count, 1)
        held.release()

    def test_release_failure_does_not_mask_successful_body(self):
        lease = Lease(self.a, "scan", "alice", "test")
        self.assertTrue(lease.acquire())
        with (
            patch.object(lease, "acquire", return_value=True),
            patch.object(self.a, "read", side_effect=Die("network unavailable")),
        ):
            with lease:
                completed = True
        self.assertTrue(completed)
        self.assertFalse(lease.acquired)

    def test_commit_identity_is_subprocess_local(self):
        names = ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL")
        run = self.a.run

        def inspect(*args, **kwargs):
            if "commit-tree" in args:
                self.assertTrue(all(name not in os.environ for name in names))
                self.assertTrue(all(name in kwargs["env"] for name in names))
            return run(*args, **kwargs)

        with environment({name: None for name in names}), patch.object(self.a, "run", side_effect=inspect):
            self.assertTrue(self.a.advance("", "a" * 40))
            self.assertTrue(all(name not in os.environ for name in names))

    def test_malformed_and_remote_errors_fail_closed(self):
        self.a.cas(CURSOR_REF, "", {"mathlib_commit": "a" * 40})
        with self.assertRaises(Die):
            self.a.cursor()
        lease = Lease(self.b, "scan", "bob", "worker1")
        self.b.cas(lease.ref, "", {"owner": "alice", "expires_at": 0})
        with self.assertRaises(Die):
            lease.acquire()
        with patch.object(self.b, "run", side_effect=Die("remote failed")), self.assertRaises(Die):
            self.b.cursor()


class InvestigationTests(unittest.TestCase):
    def setUp(self):
        self.batch = {"from": "a" * 40, "through": "c" * 40, "commits": [{"sha": "b" * 40}, {"sha": "c" * 40}]}
        self.finding = {
            "change_commit": "b" * 40,
            "mathlib_declarations": ["Mathlib.foo"],
            "tauceti_declarations": ["TauCeti.foo"],
            "classification": "equivalent",
            "title": "Adopt Mathlib foo",
            "body": "Evidence: https://github.com/example\n\nPreserve: extra API.",
        }
        self.result = {
            "from": "a" * 40,
            "through": "c" * 40,
            "complete": True,
            "examined_commits": ["b" * 40, "c" * 40],
            "findings": [self.finding],
        }

    def test_all_commits_and_completion_required(self):
        self.assertEqual(overlaps.validate_scan(self.result, self.batch), [self.finding])
        for updates in (
            {"complete": False},
            {"complete": "true"},
            {"through": "d" * 40},
            {"examined_commits": ["c" * 40]},
            {"findings": None},
        ):
            bad = {**self.result, **updates}
            with self.assertRaises(Die):
                overlaps.validate_scan(bad, self.batch)
        self.assertEqual(overlaps.validate_scan({**self.result, "findings": []}, self.batch), [])

    def test_mapping_and_preservation_required(self):
        for updates in (
            {"classification": "maybe"},
            {"change_commit": "d" * 40},
            {"body": "delete everything"},
            {"mathlib_declarations": []},
        ):
            with self.assertRaises(Die):
                overlaps.validate_scan({**self.result, "findings": [{**self.finding, **updates}]}, self.batch)

    def test_partial_publication_retry_including_closed_issue(self):
        with tempfile.TemporaryDirectory() as tmp:
            published = []
            attempts = []
            second = {**self.finding, "mathlib_declarations": ["Mathlib.bar"]}

            def invoke(argv):
                attempts.append(argv)
                if len(attempts) == 2:
                    return SimpleNamespace(returncode=1, stdout="", stderr="interrupted")
                body = json.loads(Path(argv[argv.index("--input") + 1]).read_text())["body"]
                number = 100 + len(published)
                published.append(
                    {"number": number, "body": body, "state": "closed", "labels": [{"name": overlaps.LABEL}]}
                )
                return SimpleNamespace(returncode=0, stdout=json.dumps(published[-1]), stderr="")

            gh = SimpleNamespace(_gh=invoke)
            lease = SimpleNamespace(state=SimpleNamespace(directory=Path(tmp) / "state.git"), require=lambda: None)
            with patch.object(overlaps, "issues", side_effect=lambda *_a, **_k: list(published)):
                with self.assertRaises(Die):
                    overlaps.publish(gh, [self.finding, second], lease)
                self.assertEqual(overlaps.publish(gh, [self.finding, second], lease), [100, 101])
            self.assertEqual(len(published), 2)
            self.assertEqual(len(attempts), 3)

    def test_missing_publication_label_retains_receipt_without_recreating(self):
        with tempfile.TemporaryDirectory() as tmp:
            fingerprint = overlaps.issue_id(self.finding)
            row = {"number": 123, "body": overlaps.marker(fingerprint), "labels": []}
            calls = []

            def invoke(argv):
                calls.append(argv)
                return SimpleNamespace(returncode=0, stdout=json.dumps(row), stderr="")

            gh = SimpleNamespace(_gh=invoke)
            lease = SimpleNamespace(state=SimpleNamespace(directory=Path(tmp) / "state.git"), require=lambda: None)
            with patch.object(overlaps, "issues", return_value=[]):
                for _ in range(2):
                    with self.assertRaisesRegex(Die, "issue #123 lacks"):
                        overlaps.publish(gh, [self.finding], lease)
                self.assertEqual(sum("POST" in argv for argv in calls), 1)
                row["labels"] = [{"name": overlaps.LABEL}]
                self.assertEqual(overlaps.publish(gh, [self.finding], lease), [123])
                self.assertEqual(sum("POST" in argv for argv in calls), 1)
                row["body"] = "missing finding marker"
                with self.assertRaisesRegex(Die, "issue #123 lacks"):
                    overlaps.publish(gh, [self.finding], lease)

    def test_unlabelled_issue_does_not_advance_retained_scan_cursor(self):
        from contextlib import nullcontext

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "overlap-runs" / "prior"
            work.mkdir(parents=True)
            packet = {**self.batch, "pin": "p" * 40}
            (work / "batch.json").write_text(json.dumps(packet))
            (work / "result.json").write_text(json.dumps(self.result))
            state = SimpleNamespace(
                cursor=lambda: ("checkpoint", self.batch["from"]), advance=Mock(), directory=Path(tmp) / "state.git"
            )
            lease = SimpleNamespace(require=lambda: None, state=state)
            row = {"number": 123, "body": overlaps.marker(overlaps.issue_id(self.finding)), "labels": []}
            gh = SimpleNamespace(_gh=lambda *args: SimpleNamespace(returncode=0, stdout=json.dumps(row), stderr=""))
            worker = SimpleNamespace(cfg=SimpleNamespace(state=Path(tmp), wid="test"), gh=gh)
            with (
                patch.object(overlaps, "require_shared"),
                patch.object(overlaps, "require_publication_rights"),
                patch.object(overlaps, "me", return_value="alice"),
                patch.object(overlaps, "state_for", return_value=state),
                patch.object(overlaps, "Lease", return_value=nullcontext(lease)),
                patch.object(overlaps, "sources", return_value=(Path(tmp), "t" * 40, "p" * 40)),
                patch.object(overlaps, "mathlib_history", return_value=Path(tmp)),
                patch.object(overlaps, "select_batch", return_value=["b" * 40, "c" * 40]),
                patch.object(overlaps, "issues", return_value=[]),
                self.assertRaisesRegex(Die, "issue #123 lacks"),
            ):
                overlaps.do_scan(worker, None, None, SimpleNamespace(only=["overlap-scan"]), False)
            state.advance.assert_not_called()

    def test_paused_codex_can_publish_a_retained_scan(self):
        from contextlib import nullcontext

        from tauceti_worker import agents

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prior = root / "overlap-runs" / "prior"
            prior.mkdir(parents=True)
            pin = "p" * 40
            packet = {**self.batch, "pin": pin}
            (prior / "batch.json").write_text(json.dumps(packet))
            result = prior / "result.json"
            result.write_text(json.dumps(self.result))
            profile = agents.resolve_authoring_profile("codex", cli_model="gpt-6.2-sol")
            cfg = SimpleNamespace(state=root, quota_cache=root / "cache", wid="test")
            cfg.quota_cache.mkdir()
            (cfg.quota_cache / "codex-authoring-refusal.json").write_text(
                json.dumps({"fp": "fixture-login", "model": profile.model, "until": time.time() + 300})
            )
            state = SimpleNamespace(cursor=lambda: ("checkpoint", packet["from"]), advance=Mock(return_value=True))
            lease = SimpleNamespace(require=Mock(), state=state)
            worker = SimpleNamespace(cfg=cfg, gh=Mock(), counters=Mock())
            sv, candidate = Survey(worker_id="test"), Candidate(0, "cursor")
            opts = work_units.RoundOpts(["overlap-scan"], "codex", "codex", True, False, authoring_profile=profile)
            with (
                patch.object(overlaps, "require_shared"),
                patch.object(overlaps, "require_publication_rights"),
                patch.object(overlaps, "me", return_value="alice"),
                patch.object(overlaps, "state_for", return_value=state),
                patch.object(overlaps, "Lease", return_value=nullcontext(lease)),
                patch.object(overlaps, "sources", return_value=(root, "t" * 40, pin)),
                patch.object(overlaps, "mathlib_history", return_value=root),
                patch.object(overlaps, "select_batch", return_value=[row["sha"] for row in packet["commits"]]),
                patch.object(overlaps, "publish", return_value=[123]) as publish,
                patch.object(overlaps, "make_packet") as prepare,
                patch.object(agents, "run_agent_proc") as model,
                patch.object(agents, "Quota") as quota,
                patch.object(agents, "_codex_model_probe") as probe,
                patch.object(work_units, "_still_actionable", return_value=True),
                patch.object(work_units, "_check_stage_read_quota"),
                patch.object(work_units.shutil, "which", return_value="/usr/bin/codex"),
                patch("tauceti_worker.activity.select"),
                patch("tauceti_worker.claude_api.api_mode", return_value=False),
            ):
                quota.return_value.codex_account_fingerprint.return_value = "fixture-login"
                self.assertEqual(work_units.dispatch("overlap-scan", worker, sv, candidate, opts), 0)
                publish.assert_called_once_with(worker.gh, [self.finding], lease)
                state.advance.assert_called_once_with("checkpoint", packet["through"])
                self.assertTrue(json.loads((prior / "metrics.json").read_text())["publication_retried"])
                result.unlink()
                with self.assertRaisesRegex(NoProgress, "authoring paused"):
                    work_units.dispatch("overlap-scan", worker, sv, candidate, opts)
                self.assertEqual(publish.call_count, 1)
                probe.assert_not_called()
                prepare.assert_not_called()
                model.assert_not_called()
                worker.counters.write.assert_not_called()

    def test_paginated_inventory_and_peer_pr(self):
        rows = [{"number": i, "body": "", "state": "open"} for i in range(250)]
        gh = SimpleNamespace(
            _gh=lambda *_: SimpleNamespace(returncode=0, stdout=json.dumps([rows[:100], rows[100:200], rows[200:]]))
        )
        self.assertEqual(len(overlaps.issues(gh, fresh=True)), 250)
        peer = {"number": 1, "body": overlaps.marker("a" * 64), "draft": False, "user": {"login": "bob"}}
        gh._gh = lambda *_: SimpleNamespace(returncode=0, stdout=json.dumps([[peer]]))
        self.assertEqual(overlaps.overlap_prs(gh, fresh=True)[0]["author"]["login"], "bob")


DAY = 86400.0
NOW = 1_800_000_000.0


def iso(seconds_ago: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - seconds_ago))


def holder(number, login="carol", labels=("awaiting-author",), fingerprint="f" * 64, **author):
    return {
        "number": number,
        "body": overlaps.marker(fingerprint),
        "isDraft": False,
        "author": {"login": login, **author},
        "labels": [{"name": name} for name in labels],
    }


def activity(
    number,
    login="carol",
    *,
    created=30,
    pushed=None,
    forced=None,
    labelled=None,
    labels=None,
    typename="User",
    suite=None,
):
    """A pull request activity GraphQL payload; ages are in days. `suite` dates the head's CI."""
    pushes = []
    if pushed is not None:
        pushes.append({"__typename": "PullRequestCommit", "commit": {"committedDate": iso(pushed * DAY)}})
    if forced is not None:
        pushes.append({"__typename": "HeadRefForcePushedEvent", "createdAt": iso(forced * DAY)})
    events = []
    if labelled is not None:
        events.append({"createdAt": iso(labelled * DAY), "label": {"name": "awaiting-author"}})
    head = {"oid": "h" * 40, "committedDate": iso((pushed if pushed is not None else created) * DAY)}
    head["checkSuites"] = {"nodes": [] if suite is None else [{"createdAt": iso(suite * DAY)}]}
    return {
        "number": number,
        "state": "OPEN",
        "createdAt": iso(created * DAY),
        "headRefOid": "h" * 40,
        "author": {"login": login, "__typename": typename},
        "labels": {"nodes": [{"name": name} for name in (labels or ["awaiting-author"])]},
        "commits": {"nodes": [{"commit": head}]},
        "pushes": {"nodes": pushes},
        "labelled": {"nodes": events},
    }


class FakeGraphQL:
    def __init__(self, nodes):
        self.nodes = {node["number"]: node for node in nodes}
        self.asked = []

    def _gh(self, args):
        number = int(next(a.split("=", 1)[1] for a in args if a.startswith("number=")))
        self.asked.append(number)
        payload = {"data": {"repository": {"pullRequest": self.nodes.get(number)}}}
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")


@patch.dict(os.environ, {"TAUCETI_GITHUB_CACHE_BYPASS": "1"})
@patch.object(overlaps, "me", return_value="alice")
class ReclaimTests(unittest.TestCase):
    def stalled(self, holders, nodes):
        gh = FakeGraphQL(nodes)
        return overlaps.stalled(gh, holders, now=NOW), gh

    def test_threshold_counts_from_last_push_and_labelling(self, _me):
        for pushed, labelled, expected in ((4.9, 5.5, False), (5.1, 5.5, True), (6, 4, False), (8, 7, True)):
            with self.subTest(pushed=pushed, labelled=labelled):
                result, _ = self.stalled([holder(7)], [activity(7, pushed=pushed, labelled=labelled)])
                self.assertEqual(result is not None, expected)
        with patch.dict(os.environ, {"TAUCETI_OVERLAP_RECLAIM_DAYS": "10"}):
            self.assertIsNone(self.stalled([holder(7)], [activity(7, pushed=8, labelled=8)])[0])
        with patch.dict(os.environ, {"TAUCETI_OVERLAP_RECLAIM_DAYS": "0"}):
            result, gh = self.stalled([holder(7)], [activity(7, pushed=80, labelled=80)])
            self.assertIsNone(result)
            self.assertEqual(gh.asked, [])
        with patch.dict(os.environ, {"TAUCETI_OVERLAP_RECLAIM_DAYS": "five"}), self.assertRaises(Die):
            overlaps.reclaim_days()
        self.assertEqual(overlaps.reclaim_days(), 5)

    def test_push_resets_the_reclaim(self, _me):
        stale = activity(7, pushed=9, labelled=8)
        self.assertIsNotNone(self.stalled([holder(7)], [stale])[0])
        stale["pushes"]["nodes"].append({"__typename": "PullRequestCommit", "commit": {"committedDate": iso(DAY)}})
        self.assertIsNone(self.stalled([holder(7)], [stale])[0])
        self.assertIsNone(self.stalled([holder(7)], [activity(7, pushed=9, forced=1, labelled=8)])[0])
        # An old commit pushed yesterday: its CI check suite dates the push.
        self.assertIsNone(self.stalled([holder(7)], [activity(7, pushed=9, labelled=8, suite=1)])[0])
        self.assertIsNotNone(self.stalled([holder(7)], [activity(7, pushed=9, labelled=8, suite=8.5)])[0])
        # Labelling outside the fetched history is unknown, and unknown holds the issue.
        self.assertIsNone(self.stalled([holder(7)], [activity(7, pushed=9)])[0])
        # A push removes `awaiting-author` in the review pipeline; without it the PR is never stalled.
        unlabelled = activity(7, pushed=9, labelled=8, labels=["awaiting-review"])
        self.assertIsNone(self.stalled([holder(7, labels=())], [unlabelled])[0])
        self.assertIsNone(self.stalled([holder(7)], [unlabelled])[0])

    def test_bot_and_own_prs_are_never_reclaimed(self, _me):
        for pr in (holder(7, "alice"), holder(7, "app/tauceti-review", is_bot=True), holder(7, "dependabot[bot]")):
            with self.subTest(author=pr["author"]):
                result, gh = self.stalled([pr], [activity(7, pr["author"]["login"], pushed=30, labelled=30)])
                self.assertIsNone(result)
                self.assertEqual(gh.asked, [])
        # The inventory can lag; the live author is checked again.
        self.assertIsNone(self.stalled([holder(7)], [activity(7, "alice", pushed=30, labelled=30)])[0])
        self.assertIsNone(
            self.stalled([holder(7)], [activity(7, "tauceti-review", pushed=30, labelled=30, typename="Bot")])[0]
        )

    def test_multiple_fix_prs(self, _me):
        both, _ = self.stalled(
            [holder(7), holder(8, "dave")],
            [activity(7, pushed=9, labelled=9), activity(8, "dave", pushed=6, labelled=6)],
        )
        self.assertEqual([pr["number"] for pr in both], [7, 8])
        note = overlaps.reclaim_note(both)
        self.assertIn("Supersedes #7 and #8 if they don't move; credit to @carol and @dave", note)
        self.assertIn("Never comment on", note)
        one_active, _ = self.stalled(
            [holder(7), holder(8, "dave")],
            [activity(7, pushed=9, labelled=9), activity(8, "dave", pushed=1, labelled=9)],
        )
        self.assertIsNone(one_active)
        # Once our reclaiming PR is open the issue is held again: no second reclaim.
        ours, gh = self.stalled([holder(7), holder(9, "alice", labels=())], [activity(7, pushed=9, labelled=9)])
        self.assertIsNone(ours)
        self.assertEqual(gh.asked, [])
        self.assertEqual(overlaps.reclaim_note([]), "")
        single = overlaps.reclaim_note(self.stalled([holder(7)], [activity(7, pushed=9, labelled=9)])[0])
        self.assertIn("Supersedes #7 if that one doesn't move; credit to @carol for the earlier work.", single)

    def test_survey_offers_only_stalled_issues(self, _me):
        state = SimpleNamespace(cursor=lambda: ("checkpoint", "a" * 40))
        rows = [
            {"number": n, "title": "overlap", "body": overlaps.marker(c * 64), "state": "open", "labels": []}
            for n, c in ((1, "a"), (2, "b"), (3, "c"))
        ]
        prs = [holder(7, fingerprint="a" * 64), holder(8, fingerprint="b" * 64)]
        gh = FakeGraphQL([activity(7, pushed=9, labelled=9), activity(8, pushed=1, labelled=1)])
        sv = Survey(worker_id="test")
        with (
            patch.object(overlaps, "can_push", return_value=True),
            patch.object(overlaps, "state_for", return_value=state),
            patch.object(overlaps, "sources", return_value=(Path("/tmp"), "t" * 40, "a" * 40)),
            patch.object(overlaps, "issues", return_value=rows),
            patch.object(overlaps, "overlap_prs", return_value=prs),
            patch.object(overlaps.time, "time", return_value=NOW),
        ):
            overlaps.survey_overlaps(SimpleNamespace(wid="test"), gh, sv)
        offered = {c.head: c.reason for c in sv.overlap_fix.actionable}
        self.assertEqual(sorted(offered), ["1", "3"])
        self.assertIn("reclaim: stalled contributor PR #7", offered["1"])
        self.assertNotIn("reclaim", offered["3"])

    def test_repair_credits_and_ignores_the_stalled_pr(self, _me):
        from contextlib import nullcontext

        from tauceti_worker import agents

        row = {"number": 123, "body": overlaps.marker("f" * 64), "state": "open", "labels": []}
        worker = SimpleNamespace(
            cfg=SimpleNamespace(wid="test", checkout=Path("/tmp/co"), logdir=Path("/tmp/log")),
            gh=FakeGraphQL([activity(7, pushed=9, labelled=9)]),
        )
        lease = SimpleNamespace(require=lambda: None, owner="alice/test/run", key="overlap-fix/123")
        prompts = []

        def agent(_cwd, prompt, *_args, **_kw):
            prompts.append(prompt)
            return 0

        for after, outcome in (([holder(7)], NoProgress), ([holder(7), holder(9, "alice", labels=())], 0)):
            with (
                patch.object(overlaps, "require_shared"),
                patch.object(overlaps, "state_for", return_value=None),
                patch.object(overlaps, "Lease", return_value=nullcontext(lease)),
                patch.object(overlaps, "issues", return_value=[row]),
                patch.object(overlaps, "ensure_fork", return_value="alice/TauCeti"),
                patch.object(overlaps, "overlap_prs", side_effect=[[holder(7)], after]),
                patch.object(overlaps.time, "time", return_value=NOW),
                patch.object(agents, "prepare_checkout", return_value=True),
                patch.object(agents, "run_agent_host", side_effect=agent),
                patch.object(work_units, "_effective_authoring_profile", return_value="codex"),
            ):
                if outcome is NoProgress:
                    with self.assertRaises(NoProgress):
                        overlaps.do_fix(worker, None, Candidate(0, "123"), None, False)
                else:
                    self.assertEqual(overlaps.do_fix(worker, None, Candidate(0, "123"), None, False), 0)
        self.assertIn("Supersedes #7 if that one doesn't move; credit to @carol", prompts[0])
        self.assertIn("not named as reclaimed above", prompts[0])
        self.assertIn("#7 at " + "h" * 40, prompts[0])
        self.assertIn("do not publish, and stop", prompts[0])
        # A push between survey and launch keeps the issue held: no agent runs.
        worker.gh = FakeGraphQL([activity(7, pushed=0.5, labelled=9)])
        with (
            patch.object(overlaps, "require_shared"),
            patch.object(overlaps, "state_for", return_value=None),
            patch.object(overlaps, "Lease", return_value=nullcontext(lease)),
            patch.object(overlaps, "issues", return_value=[row]),
            patch.object(overlaps, "overlap_prs", return_value=[holder(7)]),
            patch.object(overlaps.time, "time", return_value=NOW),
            patch.object(agents, "run_agent_host", side_effect=AssertionError("reclaimed after a push")),
        ):
            self.assertIsNone(overlaps.do_fix(worker, None, Candidate(0, "123"), None, False))


class BatchTests(unittest.TestCase):
    def test_chronology_bounds_and_no_gap(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            environment(
                {
                    "GIT_AUTHOR_NAME": "test",
                    "GIT_COMMITTER_NAME": "test",
                    "GIT_AUTHOR_EMAIL": "test@test",
                    "GIT_COMMITTER_EMAIL": "test@test",
                }
            ),
        ):
            repo = Path(tmp)
            git("init", "-b", "master", repo)
            shas = []
            for i in range(5):
                (repo / "content").write_text(str(i))
                git("add", "content", cwd=repo)
                git("commit", "-m", str(i), cwd=repo)
                shas.append(git("rev-parse", "HEAD", cwd=repo).stdout.strip())
            bare = repo / ".git"
            self.assertEqual(overlaps.select_batch(bare, shas[0], shas[4], 2), shas[1:3])
            self.assertEqual(overlaps.select_batch(bare, shas[3], shas[4], 20), shas[4:])
            self.assertEqual(overlaps.select_batch(bare, shas[4], shas[4], 20), [])
            with self.assertRaises(Die):
                overlaps.select_batch(bare, shas[4], shas[0], 2)

    def test_first_parent_merge_includes_side_branch_change(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            environment(
                {
                    "GIT_AUTHOR_NAME": "test",
                    "GIT_COMMITTER_NAME": "test",
                    "GIT_AUTHOR_EMAIL": "test@test",
                    "GIT_COMMITTER_EMAIL": "test@test",
                }
            ),
        ):
            repo = Path(tmp)
            git("init", "-b", "master", repo)
            git("commit", "--allow-empty", "-m", "base", cwd=repo)
            base = git("rev-parse", "HEAD", cwd=repo).stdout.strip()
            git("checkout", "-b", "side", cwd=repo)
            (repo / "Mathlib").mkdir()
            (repo / "Mathlib/Side.lean").write_text("theorem side : True := trivial\n")
            git("add", ".", cwd=repo)
            git("commit", "-m", "side", cwd=repo)
            git("checkout", "master", cwd=repo)
            git("merge", "--no-ff", "side", "-m", "merge", cwd=repo)
            merged = git("rev-parse", "HEAD", cwd=repo).stdout.strip()
            self.assertEqual(overlaps.select_batch(repo / ".git", base, merged, 20), [merged])
            changes = overlaps.history(repo / ".git", "diff", merged + "^1", merged).stdout
            self.assertIn("theorem side", changes)


class DispatchTests(unittest.TestCase):
    def test_missing_shared_access_never_uses_private_state_or_launches(self):
        worker = SimpleNamespace(cfg=SimpleNamespace(wid="test"), gh=None)
        sv = Survey(worker_id="test")
        with (
            patch.object(overlaps, "can_push", return_value=False),
            patch.object(overlaps, "shared_claims_granted", return_value=False),
            patch.object(overlaps, "state_for", side_effect=AssertionError("private coordination")),
        ):
            overlaps.survey_overlaps(worker.cfg, worker.gh, sv)
            self.assertFalse(sv.overlap_scan.actionable)
            self.assertFalse(sv.overlap_fix.actionable)
            self.assertIn("no private-fork fallback", sv.overlap_scan.suppressed[0].reason)
            for action in (overlaps.do_scan, overlaps.do_fix):
                with self.assertRaises(NoProgress):
                    action(worker, sv, Candidate(0, "123"), None, False)

    def test_scan_requires_label_rights_without_blocking_fork_repairs(self):
        from tauceti_worker import agents

        state = SimpleNamespace(cursor=lambda: ("checkpoint", "a" * 40))
        worker = SimpleNamespace(cfg=SimpleNamespace(wid="test"), gh=None)
        row = {"number": 123, "title": "overlap", "body": overlaps.marker("f" * 64), "state": "open", "labels": []}
        sv = Survey(worker_id="test")
        with (
            patch.object(overlaps, "can_push", side_effect=lambda repo: repo == overlaps.CLAIMS),
            patch.object(overlaps, "shared_claims_granted", return_value=True),
            patch.object(overlaps, "state_for", return_value=state),
            patch.object(overlaps, "sources", return_value=(Path("/tmp"), "t" * 40, "b" * 40)),
            patch.object(overlaps, "issues", return_value=[row]),
            patch.object(overlaps, "overlap_prs", return_value=[]),
            patch.object(overlaps, "me", return_value="alice"),
            patch.object(agents, "run_agent_proc", side_effect=AssertionError("paid scan without label rights")),
        ):
            overlaps.survey_overlaps(worker.cfg, worker.gh, sv)
            self.assertFalse(sv.overlap_scan.actionable)
            self.assertIn("required to label findings", sv.overlap_scan.suppressed[0].reason)
            self.assertEqual(len(sv.overlap_fix.actionable), 1)
            with self.assertRaises(NoProgress):
                overlaps.do_scan(worker, sv, Candidate(0, "cursor"), SimpleNamespace(only=["overlap-scan"]), False)

    def test_invalid_range_declines_automatic_scan_but_focused_scan_is_loud(self):
        from contextlib import nullcontext

        from tauceti_worker import agents

        state = SimpleNamespace(cursor=lambda: ("checkpoint", "a" * 40))
        lease = SimpleNamespace(require=lambda: None)
        worker = SimpleNamespace(cfg=SimpleNamespace(wid="test"), gh=None)
        with (
            patch.object(overlaps, "require_shared"),
            patch.object(overlaps, "require_publication_rights"),
            patch.object(overlaps, "state_for", return_value=state),
            patch.object(overlaps, "Lease", side_effect=lambda *args: nullcontext(lease)),
            patch.object(overlaps, "me", return_value="alice"),
            patch.object(overlaps, "sources", return_value=(Path("/tmp"), "t" * 40, "b" * 40)),
            patch.object(overlaps, "mathlib_history", return_value=Path("/tmp")),
            patch.object(overlaps, "select_batch", side_effect=overlaps.HistoryRangeError("pin reverted")),
            patch.object(agents, "run_agent_proc", side_effect=AssertionError("paid scan for invalid history")),
        ):
            self.assertIsNone(overlaps.do_scan(worker, None, None, SimpleNamespace(only=[]), False))
            sv = Survey(worker_id="test")
            sv.overlap_scan.actionable.append(Candidate(0, "cursor", "pin changed"))
            worker.rs = worker.counters = None
            stages = []

            def dispatch(stage, current, survey, candidate, opts):
                stages.append(stage)
                return overlaps.do_scan(current, survey, candidate, opts, False) if stage == "overlap-scan" else 0

            opts = SimpleNamespace(only=[], dry_run=True, prs=(), work_model="codex", sandbox_host=True)
            with (
                patch.object(work_units, "survey", return_value=sv),
                patch.object(work_units, "dispatch", side_effect=dispatch),
                patch.object(work_units, "throttle_review"),
            ):
                self.assertEqual(work_units.run_round(worker, opts), 0)
            self.assertEqual(stages, ["overlap-scan", "roadmap"])
            with self.assertRaisesRegex(overlaps.HistoryRangeError, "pin reverted"):
                overlaps.do_scan(worker, None, None, SimpleNamespace(only=["overlap-scan"]), False)

    def test_repair_recognizes_peer_pr_without_launching(self):
        from contextlib import nullcontext

        from tauceti_worker import agents

        fingerprint = "f" * 64
        row = {"number": 123, "body": overlaps.marker(fingerprint), "state": "open", "labels": []}
        worker = SimpleNamespace(cfg=SimpleNamespace(wid="test"), gh=None)
        lease = SimpleNamespace(require=lambda: None)
        with (
            patch.object(overlaps, "require_shared"),
            patch.object(overlaps, "me", return_value="alice"),
            patch.object(overlaps, "state_for", return_value=None),
            patch.object(overlaps, "Lease", return_value=nullcontext(lease)),
            patch.object(overlaps, "issues", return_value=[row]),
            patch.object(overlaps, "overlap_prs", return_value=[{"body": row["body"], "author": {"login": "bob"}}]),
            patch.object(agents, "run_agent_host", side_effect=AssertionError("duplicate repair")),
        ):
            self.assertIsNone(overlaps.do_fix(worker, None, Candidate(0, "123"), None, False))

    def test_repair_host_enforces_claim_and_marker(self):
        from contextlib import nullcontext

        from tauceti_worker import agents

        row = {"number": 123, "body": overlaps.marker("f" * 64), "state": "open", "labels": []}
        worker = SimpleNamespace(
            cfg=SimpleNamespace(wid="test", checkout=Path("/tmp/co"), logdir=Path("/tmp/log")), gh=None
        )
        lease = SimpleNamespace(require=lambda: None, owner="alice/test/run", key="overlap-fix/123")
        import os

        def agent(_cwd, prompt, *_args, **_kw):
            self.assertEqual(os.environ["TAUCETI_AUTHOR_CLAIM_KEY"], lease.key)
            self.assertEqual(os.environ["TAUCETI_TARGET_MARKER"], row["body"])
            # The lease token goes to the wrappers; the worker id stays the worker's, which the
            # shared Mathlib allowlist is keyed on (ref-520: every chungus2 overlap-fix was refused).
            self.assertEqual(os.environ["TAUCETI_CLAIM_OWNER"], lease.owner)
            self.assertEqual(os.environ.get("TAUCETI_WORKER_ID"), "test")
            self.assertIn("--head alice:<branch>", prompt)
            self.assertNotIn("--head alice/TauCeti:", prompt)
            return 0

        with (
            patch.dict(os.environ, {"TAUCETI_WORKER_ID": "test"}),
            patch.object(overlaps, "require_shared"),
            patch.object(overlaps, "me", return_value="alice"),
            patch.object(overlaps, "state_for", return_value=None),
            patch.object(overlaps, "Lease", return_value=nullcontext(lease)),
            patch.object(overlaps, "issues", return_value=[row]),
            patch.object(overlaps, "ensure_fork", return_value="alice/TauCeti"),
            patch.object(overlaps, "overlap_prs", side_effect=[[], [{"body": row["body"]}]]),
            patch.object(agents, "prepare_checkout", return_value=True),
            patch.object(agents, "run_agent_host", side_effect=agent),
            patch.object(work_units, "_effective_authoring_profile", return_value="codex"),
        ):
            self.assertEqual(overlaps.do_fix(worker, None, Candidate(0, "123"), None, False), 0)

    def test_repair_refused_by_provider_is_no_progress(self):
        # 30 Nov 2026: with the API key out of credit, tauchonki recorded 18 overlap-fix rounds as
        # `failed` although no agent ran. A refusal ends the round as no-progress; a real agent
        # failure still returns its exit status.
        from contextlib import nullcontext

        from tauceti_worker import agents

        row = {"number": 123, "body": overlaps.marker("f" * 64), "state": "open", "labels": []}
        worker = SimpleNamespace(
            cfg=SimpleNamespace(wid="test", checkout=Path("/tmp/co"), logdir=Path("/tmp/log")), gh=None
        )
        lease = SimpleNamespace(require=lambda: None, owner="alice/test/run", key="overlap-fix/123")
        for failure in ("provider credit balance exhausted", None):

            def agent(*_args, failure=failure, **_kw):
                agents._LAST_AGENT_FAILURE = failure
                return 1

            with (
                patch.object(overlaps, "require_shared"),
                patch.object(overlaps, "me", return_value="alice"),
                patch.object(overlaps, "state_for", return_value=None),
                patch.object(overlaps, "Lease", return_value=nullcontext(lease)),
                patch.object(overlaps, "issues", return_value=[row]),
                patch.object(overlaps, "ensure_fork", return_value="alice/TauCeti"),
                patch.object(overlaps, "overlap_prs", return_value=[]),
                patch.object(agents, "prepare_checkout", return_value=True),
                patch.object(agents, "run_agent_host", side_effect=agent),
                patch.object(work_units, "_effective_authoring_profile", return_value="codex"),
            ):
                try:
                    if failure:
                        with self.assertRaisesRegex(NoProgress, "credit balance exhausted"):
                            overlaps.do_fix(worker, None, Candidate(0, "123"), None, False)
                        self.assertIsNone(agents._LAST_AGENT_FAILURE)
                    else:
                        self.assertEqual(overlaps.do_fix(worker, None, Candidate(0, "123"), None, False), 1)
                finally:
                    agents._LAST_AGENT_FAILURE = None

    def test_completed_local_result_retries_publication_without_another_agent(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "overlap-runs" / "old"
            work.mkdir(parents=True)
            packet = {"from": "a" * 40, "through": "b" * 40, "pin": "p" * 40, "commits": [{"sha": "b" * 40}]}
            (work / "batch.json").write_text(json.dumps(packet))
            (work / "result.json").write_text(
                json.dumps(
                    {
                        "from": "a" * 40,
                        "through": "b" * 40,
                        "examined_commits": ["b" * 40],
                        "complete": True,
                        "findings": [],
                    }
                )
            )
            state = SimpleNamespace(cursor=lambda: ("old-checkpoint", "a" * 40), advance=lambda *_: True)
            lease = SimpleNamespace(require=lambda: None)
            worker = SimpleNamespace(cfg=SimpleNamespace(state=Path(tmp), wid="test"), gh=None)
            from contextlib import nullcontext

            from tauceti_worker import agents

            with (
                patch.object(overlaps, "require_shared"),
                patch.object(overlaps, "require_publication_rights"),
                patch.object(overlaps, "me", return_value="alice"),
                patch.object(overlaps, "state_for", return_value=state),
                patch.object(overlaps, "Lease", return_value=nullcontext(lease)),
                patch.object(overlaps, "sources", return_value=(Path(tmp), "t" * 40, "p" * 40)),
                patch.object(overlaps, "mathlib_history", return_value=Path(tmp)),
                patch.object(overlaps, "select_batch", return_value=["b" * 40]),
                patch.object(agents, "run_agent_proc", side_effect=AssertionError("repeated model call")),
            ):
                self.assertEqual(overlaps.do_scan(worker, None, None, None, False), 0)
            self.assertTrue(json.loads((work / "metrics.json").read_text())["publication_retried"])


class InterfaceTests(unittest.TestCase):
    def test_guarded_agent_preserves_exit_status_and_closed_stdin(self):
        from tauceti_worker import agents

        with tempfile.TemporaryDirectory() as tmp:
            for status in (0, 7):
                rc = agents.run_agent_proc(
                    [sys.executable, "-c", f"import sys; assert sys.stdin.read()==''; sys.exit({status})"],
                    env=dict(os.environ),
                    logdir=Path(tmp),
                    label=f"exit-{status}",
                    provider="test",
                    cancel_event=threading.Event(),
                )
                self.assertEqual(rc, status)

    def test_killed_worker_cannot_leave_detached_agent_or_tools_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            ready = Path(tmp) / "ready.json"
            child = (
                "import json,os,subprocess,sys,time; from pathlib import Path; "
                "tool=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); "
                f"Path({str(ready.with_suffix('.tmp'))!r}).write_text(json.dumps([os.getpid(),tool.pid])); "
                f"os.replace({str(ready.with_suffix('.tmp'))!r}, {str(ready)!r}); "
                "time.sleep(30)"
            )
            worker = (
                "import os,threading; from pathlib import Path; "
                "from tauceti_worker.agents import run_agent_proc; "
                f"run_agent_proc({[sys.executable, '-c', child]!r}, env=dict(os.environ), "
                f"logdir=Path({tmp!r}), label='bound', provider='test', cancel_event=threading.Event())"
            )
            proc = subprocess.Popen(
                [sys.executable, "-c", worker], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            pgid = None
            try:
                deadline = time.monotonic() + 5
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(ready.exists(), "agent never started")
                pids = json.loads(ready.read_text())
                pgid = os.getpgid(pids[0])
                proc.kill()  # SIGKILL bypasses worker finally/atexit handlers.
                proc.wait(timeout=3)

                def running(pid):
                    status = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
                    return bool(status.stdout.strip()) and not status.stdout.strip().startswith("Z")

                deadline = time.monotonic() + 4
                while any(running(pid) for pid in pids) and time.monotonic() < deadline:
                    time.sleep(0.03)
                self.assertFalse(any(running(pid) for pid in pids), "detached agent/tool survived worker death")
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=3)
                if pgid is not None:
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    def test_scan_loop_runs_with_rest_budget_when_graphql_is_exhausted(self):
        from tauceti_worker import loop

        args = SimpleNamespace(ignore_quota=False, bubble=False, quota_cmd=None)
        for only, expected_launch in ((["overlap-scan"], True), (["overlap-fix"], False), ([], False)):
            with (
                patch.dict(os.environ, {"TAUCETI_GITHUB_STATE_URL": ""}),
                patch.object(loop, "api_mode", return_value=False),
                patch.object(loop, "choose_model", return_value=("codex", {})),
                patch.object(loop, "github_budget", return_value={"core": (5000, 0), "graphql": (0, 9999999999)}),
                patch.object(loop, "run_round_subprocess", side_effect=KeyboardInterrupt) as launch,
                patch.object(loop.time, "sleep", side_effect=KeyboardInterrupt),
            ):
                loop.cmd_loop(args, SimpleNamespace(wid="test"), only=only, agent="codex")
                self.assertEqual(launch.called, expected_launch)

    def test_lost_lease_stops_agent_and_records_telemetry(self):
        from tauceti_worker import agents

        with tempfile.TemporaryDirectory() as tmp:
            event = threading.Event()
            ready = Path(tmp) / "agent-ready"

            def lose_lease_once_running() -> None:
                # Lose the lease only after the agent is running: a fixed delay can expire before
                # the launch on a loaded CI runner, which tests the pre-launch check instead.
                deadline = time.monotonic() + 60
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                event.set()

            timer = threading.Thread(target=lose_lease_once_running, daemon=True)
            timer.start()
            try:
                rc = agents.run_agent_proc(
                    [
                        sys.executable,
                        "-u",
                        "-c",
                        "import pathlib, sys, time; pathlib.Path(sys.argv[1]).touch(); print('ready', flush=True); time.sleep(30)",
                        str(ready),
                    ],
                    env=dict(os.environ),
                    logdir=Path(tmp),
                    label="cancel",
                    provider="test",
                    cancel_event=event,
                )
            finally:
                event.set()
                timer.join()
            self.assertLess(rc, 0)
            telemetry = json.loads((Path(tmp) / "cancel-telemetry.json").read_text())
            self.assertEqual(telemetry["compactions"], 0)
            retained = list(Path(tmp).glob("cancel-20*-telemetry.json"))
            self.assertEqual(len(retained), 1)
            self.assertEqual(json.loads(retained[0].read_text()), telemetry)

    def test_successful_bulk_read_does_not_run_rate_limit_regex(self):
        from tauceti_worker import github_transport as transport

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"TAUCETI_GITHUB_SHARED_DIR": tmp, "GH_TOKEN": "test"}),
            patch.object(
                transport.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, "pull request " * 50000, ""),
            ),
        ):
            started = time.monotonic()
            result = transport.execute(["gh", "api", "repos/a/b/pulls"])
            self.assertEqual(result.returncode, 0)
            self.assertLess(time.monotonic() - started, 2)

    def test_flags_keys_and_targeting(self):
        args = build_parser().parse_args(["work", "--only", "overlap-scan", "--overlap-batch-commits", "40"])
        self.assertEqual(args.overlap_batch_commits, 40)
        self.assertEqual(KIND_KEYS["8"], "lint-repair")
        self.assertEqual(KIND_KEYS["9"], "overlap-scan")
        self.assertEqual(KIND_KEYS["0"], "overlap-fix")
        for name in ("overlap-scan", "overlap-fix"):
            with self.assertRaises(SystemExit):
                raise_on_untargetable_tasks((123,), [name])

    def test_compaction_and_usage_allowlist(self):
        for provider, event in (
            ("claude", {"type": "system", "subtype": "compact_boundary", "thinking": "secret"}),
            ("codex", {"type": "context.compacted", "encrypted_content": "secret"}),
        ):
            renderer = AgentTranscriptRenderer(provider)
            self.assertNotIn("secret", renderer.render_line(json.dumps(event)))
            self.assertEqual(renderer.compactions, 1)
            renderer.render_line(
                json.dumps(
                    {
                        "type": "result" if provider == "claude" else "turn.completed",
                        "usage": {"input_tokens": 42, "output_tokens": 7, "secret": 99},
                    }
                )
            )
            self.assertEqual(renderer.usage, {"input_tokens": 42, "output_tokens": 7})

    def test_focused_scan_skips_pr_review_survey_and_dry_run_has_no_writes(self):
        sv = Survey(worker_id="test")
        sv.overlap_scan.actionable.append(Candidate(0, "a" * 40, "behind"))
        worker = SimpleNamespace(cfg=SimpleNamespace(wid="test"), gh=None, rs=None, counters=None)
        opts = SimpleNamespace(only=["overlap-scan"], dry_run=True, work_model="codex", sandbox_host=True, prs=())

        def fill(_cfg, _gh, actual, **_kw):
            actual.overlap_scan = sv.overlap_scan

        with (
            patch.object(overlaps, "survey_overlaps", side_effect=fill),
            patch.object(work_units, "survey", side_effect=AssertionError("unrelated survey")),
            patch.object(overlaps, "do_scan", side_effect=AssertionError("write")),
        ):
            self.assertEqual(work_units.run_round(worker, opts), 0)


if __name__ == "__main__":
    unittest.main()
