#!/usr/bin/env python3
"""`main-YYYY-MM-DD` tags go only on nightly-verified commits the security audit covers."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tauceti_worker import audit_pool as pool
from tauceti_worker import security_audit as sa
from tauceti_worker import snapshot_tags as st
from tauceti_worker.config import NoProgress

NOW = datetime(2026, 12, 3, 12, tzinfo=UTC)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "src"
        self.root.mkdir()
        self.git("init", "-q", "-b", "main")
        self.shas = [self.commit(i) for i in range(6)]
        self.repo = self.root / ".git"
        self.work = Path(self.tmp.name) / "work"
        self.work.mkdir()
        self.cursor = self.shas[3]
        self.main = self.shas[-1]
        self.tags: dict[str, str] = {}
        self.runs: list[dict] = []
        self.jobs: dict[int, list[dict]] = {}
        self.posts: list[tuple[str, dict, bool]] = []
        self.fail_ref = False
        st._jobs_seen.clear()

        def api(path, *, method="GET", body=None, as_app=False):
            if method == "POST":
                self.posts.append((path, body, as_app))
                if path.endswith("/git/tags"):
                    return {"sha": "f" * 40, "tag": body["tag"], "object": {"sha": body["object"], "type": "commit"}}
                if path.endswith("/git/refs"):
                    if self.fail_ref:
                        raise NoProgress("security-audit: GitHub request failed: Reference already exists")
                    name = body["ref"].removeprefix("refs/tags/")
                    self.tags[name] = self.tag_targets.pop(body["sha"], self.pending)
                    return {"ref": body["ref"]}
                raise AssertionError(path)
            if "/workflows/" in path:
                return {"workflow_runs": self.runs}
            if "/jobs" in path:
                run_id = int(path.split("/runs/")[1].split("/")[0])
                return {"jobs": self.jobs.get(run_id, [])}
            raise AssertionError(path)

        self.tag_targets: dict[str, str] = {}
        self.pending = None
        original_api = api

        def tracking_api(path, *, method="GET", body=None, as_app=False):
            if method == "POST" and path.endswith("/git/tags"):
                self.pending = body["object"]
            return original_api(path, method=method, body=body, as_app=as_app)

        patches = [
            patch.object(sa, "api", side_effect=tracking_api),
            patch.object(sa, "app_dir", return_value=Path("/app")),
            patch.object(sa, "refresh"),
            patch.object(
                sa, "remote_sha", side_effect=lambda branch: self.cursor if branch == sa.CURSOR else self.main
            ),
            patch.object(st, "remote_tags", side_effect=lambda: dict(self.tags)),
            patch.object(st, "datetime", wraps=datetime),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        st.datetime.now.return_value = NOW

    def git(self, *args):
        env = {
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        return subprocess.check_output(["git", "-C", str(self.root), *args], env=env).decode().strip()

    def commit(self, i):
        (self.root / "A.lean").write_text(f"theorem a{i} : True := trivial\n")
        self.git("add", "A.lean")
        self.git("commit", "-qm", f"c{i}")
        return self.git("rev-parse", "HEAD")

    def nightly(self, run_id, sha, date, *, candidate="success", event="schedule", hour=15, **extra):
        self.runs.append(self.nightly_run(run_id, sha, date, event=event, hour=hour, **extra))
        self.jobs[run_id] = [
            {"name": "run / verify", "conclusion": "success"},
            {"name": st.CANDIDATE_JOB, "conclusion": candidate},
        ]

    def nightly_run(self, run_id, sha, date, *, event="schedule", hour=15, **extra):
        return {
            "id": run_id,
            "run_attempt": 1,
            "event": event,
            "head_branch": "main",
            "head_sha": sha,
            "path": st.WORKFLOW_PATH,
            "status": "completed",
            "conclusion": "success",
            "head_repository": {"full_name": "TauCetiProject/TauCeti"},
            "created_at": f"{date}T{hour:02d}:25:00Z",
            "html_url": f"https://github.com/TauCetiProject/TauCeti/actions/runs/{run_id}",
            **extra,
        }

    def run_tags(self):
        return st.run(self.work, self.repo)


class Tagging(Fixture):
    def test_tags_an_audited_nightly_annotated_as_the_app(self):
        self.nightly(1, self.shas[2], "2026-12-01")
        self.assertEqual(self.run_tags(), ["main-2026-12-01"])
        self.assertEqual(self.tags, {"main-2026-12-01": self.shas[2]})
        (tag_path, tag_body, tag_app), (ref_path, ref_body, ref_app) = self.posts
        self.assertTrue(tag_path.endswith("/git/tags") and ref_path.endswith("/git/refs"))
        self.assertTrue(tag_app and ref_app)
        self.assertEqual(tag_body["object"], self.shas[2])
        self.assertIn("https://github.com/TauCetiProject/TauCeti/actions/runs/1", tag_body["message"])
        self.assertIn(f"Security-audit cursor: {self.shas[3]}", tag_body["message"])
        # The ref names the annotated tag object, never the commit directly.
        self.assertEqual(ref_body, {"ref": "refs/tags/main-2026-12-01", "sha": "f" * 40})
        self.assertIn("snapshot_tag", (self.work / "ledger.jsonl").read_text())

    def test_waits_for_the_audit_then_tags_late_with_the_nightly_date(self):
        self.nightly(1, self.shas[5], "2026-12-01")
        self.assertEqual(self.run_tags(), [])
        self.assertEqual(self.posts, [])
        self.cursor = self.shas[5]  # The cursor advances days later.
        self.assertEqual(self.run_tags(), ["main-2026-12-01"])
        self.assertEqual(self.tags, {"main-2026-12-01": self.shas[5]})

    def test_a_failed_or_unpublished_nightly_is_never_a_candidate(self):
        self.nightly(1, self.shas[1], "2026-12-01", candidate="skipped")
        self.nightly(2, self.shas[2], "2026-12-02", conclusion="failure")
        self.nightly(3, self.shas[2], "2026-12-02", event="push")
        self.nightly(4, self.shas[2], "2026-12-02", head_repository={"full_name": "someone/TauCeti"})
        self.assertEqual(self.run_tags(), [])
        self.assertEqual(self.posts, [])

    def test_no_tag_on_a_day_without_a_new_verified_commit(self):
        self.tags = {"main-2026-12-01": self.shas[2]}
        self.nightly(2, self.shas[2], "2026-12-02")  # main did not move.
        self.nightly(3, self.shas[1], "2026-12-03")  # Behind an earlier tag.
        self.assertEqual(self.run_tags(), [])

    def test_a_tagged_date_is_final(self):
        self.tags = {"main-2026-12-01": self.shas[1]}
        self.nightly(1, self.shas[2], "2026-12-01", hour=20)
        self.assertEqual(self.run_tags(), [])
        self.assertEqual(self.tags, {"main-2026-12-01": self.shas[1]})

    def test_one_tag_per_date_on_its_newest_audited_candidate(self):
        self.nightly(1, self.shas[1], "2026-12-01", hour=1)
        self.nightly(2, self.shas[2], "2026-12-01", hour=15)
        self.nightly(3, self.shas[5], "2026-12-01", hour=20)  # Not yet audited.
        self.nightly(4, self.shas[3], "2026-12-02")
        self.assertEqual(self.run_tags(), ["main-2026-12-01", "main-2026-12-02"])
        self.assertEqual(self.tags, {"main-2026-12-01": self.shas[2], "main-2026-12-02": self.shas[3]})

    def test_rechecks_fresh_refs_before_pushing(self):
        self.nightly(1, self.shas[2], "2026-12-01")
        real = st.audited_history
        calls = []

        def racing(repo):
            calls.append(1)
            if len(calls) == 2:
                self.tags["main-2026-12-01"] = self.shas[1]  # Created elsewhere in between.
            return real(repo)

        with patch.object(st, "audited_history", side_effect=racing):
            self.assertEqual(self.run_tags(), [])
        self.assertEqual(self.posts, [])
        self.assertEqual(self.tags["main-2026-12-01"], self.shas[1])

    def test_an_existing_ref_on_the_same_commit_is_a_no_op_and_never_moved(self):
        self.nightly(1, self.shas[2], "2026-12-01")
        self.fail_ref = True
        with patch.object(st, "remote_tags", side_effect=[{}, {}, {"main-2026-12-01": self.shas[2]}]):
            self.assertEqual(self.run_tags(), [])
        self.assertFalse(any("PATCH" in str(p) or "DELETE" in str(p) for p in self.posts))
        with patch.object(st, "remote_tags", side_effect=[{}, {}, {"main-2026-12-01": self.shas[1]}]):
            with self.assertRaises(NoProgress):
                self.run_tags()

    def test_without_the_app_nothing_is_tagged(self):
        self.nightly(1, self.shas[2], "2026-12-01")
        with patch.object(sa, "app_dir", return_value=None):
            self.assertEqual(self.run_tags(), [])
        self.assertEqual(self.posts, [])

    def test_a_cursor_off_main_tags_nothing(self):
        self.nightly(1, self.shas[2], "2026-12-01")
        self.git("checkout", "-q", "-b", "side", self.shas[1])
        self.cursor = self.commit(99)
        with self.assertRaises(sa.Die):
            self.run_tags()
        self.assertEqual(self.posts, [])

    def test_nightlies_outside_the_window_are_ignored(self):
        self.nightly(1, self.shas[2], "2026-10-01")
        self.assertEqual(self.run_tags(), [])


class Pagination(Fixture):
    def test_reads_every_page_of_runs(self):
        filler = [self.nightly_run(1000 + i, self.shas[1], "2026-12-02", event="push") for i in range(100)]
        self.nightly(1, self.shas[2], "2026-12-01")
        pages = {1: filler, 2: self.runs}
        seen = []

        def api(path, *, method="GET", body=None, as_app=False):
            if "/workflows/" in path:
                seen.append(path)
                return {"workflow_runs": pages.get(int(path.rsplit("page=", 1)[1]), [])}
            return {"jobs": self.jobs.get(int(path.split("/runs/")[1].split("/")[0]), [])}

        with patch.object(sa, "api", side_effect=api):
            self.assertEqual([c["sha"] for c in st.candidates(NOW)], [self.shas[2]])
        self.assertEqual(len(seen), 2)
        self.assertIn("created=%3E%3D2026-11-03", seen[0])


class PoolHook(unittest.TestCase):
    def pool(self):
        p = pool.Pool.__new__(pool.Pool)
        p.work = p.repo = Path("/nonexistent")
        p.snapshot_cursor, p.snapshot_at, p.snapshot_wait_until, p.api_wait_until = None, 0.0, 0.0, 0.0
        return p

    def test_checks_on_cursor_moves_and_periodically(self):
        p = self.pool()
        clock = [10_000.0]
        with (
            patch.object(pool.time, "time", side_effect=lambda: clock[0]),
            patch.object(st, "run", return_value=[]) as run,
        ):
            p.snapshots("a")
            p.snapshots("a")
            self.assertEqual(run.call_count, 1)
            clock[0] += pool.SNAPSHOT_MIN_SECONDS
            p.snapshots("b")  # The cursor moved.
            self.assertEqual(run.call_count, 2)
            clock[0] += pool.SNAPSHOT_MIN_SECONDS
            p.snapshots("b")
            self.assertEqual(run.call_count, 2)
            clock[0] += st.INTERVAL
            p.snapshots("b")  # Periodic: a nightly may have finished.
            self.assertEqual(run.call_count, 3)

    def test_a_failure_backs_off_on_its_own_clock_and_never_raises(self):
        p = self.pool()
        clock = [10_000.0]
        with (
            patch.object(pool.time, "time", side_effect=lambda: clock[0]),
            patch.object(st, "run", side_effect=NoProgress("API rate limit exceeded")) as run,
        ):
            p.snapshots("a")
            clock[0] += st.INTERVAL
            p.snapshots("b")
            self.assertEqual(run.call_count, 1)
            clock[0] += st.BACKOFF
            p.snapshots("c")
            self.assertEqual(run.call_count, 2)
        self.assertEqual(p.api_wait_until, 0.0)  # The audit's own GitHub backoff is untouched.


if __name__ == "__main__":
    unittest.main()
