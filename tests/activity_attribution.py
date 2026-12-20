#!/usr/bin/env python3
"""Measured cost shares, unchanged spending, bounded local records and cheap readers."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tauceti_worker import activity as a
from tauceti_worker import activity_attribution as attr
from tauceti_worker import activity_attribution_prepare as adapter
from tauceti_worker import activity_costs, activity_summary
from tauceti_worker.budget import Budget

REPO = "org/project"


class AttributionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.now = 2_000_000
        env = patch.dict(
            os.environ,
            dict(
                TAUCETI_ACTIVITY_DIR=str(self.root / "activity"),
                TAUCETI_BUDGET_DIR=str(self.root / "budget"),
                TAUCETI_FLEET_EVENTS=str(self.root / "events.jsonl"),
                TAUCETI_FLEET_MACHINE_ID="machine",
                TAUCETI_WORKER_ID="worker",
                TAUCETI_ACTIVITY_REVIEW_ARCHIVES=str(self.root / "archive"),
                XDG_CACHE_HOME=str(self.root / "cache"),
            ),
        )
        env.start()
        self.addCleanup(env.stop)
        self.db = a._connect()
        self.addCleanup(self.db.close)
        self.ledger = []
        git = self.root / "archive" / ".git"
        git.mkdir(parents=True)
        (git / "HEAD").write_text("a" * 40 + "\n")
        (git / "FETCH_HEAD").write_text("a" * 40 + "\tbranch main\n")
        os.utime(git / "FETCH_HEAD", (self.now, self.now))

    def event(self, kind, **fields):
        value = dict(version=1, id=str(fields), kind=kind, at=self.now - 190, worker="worker", group="machine")
        value.update(fields)
        a._ingest(self.db, value)

    def pr(self, number, loc, *, owned=True, age=100):
        table = "prs" if owned else "pr_observations"
        columns = "repo,number,head,state,landed" + (",worker,scope,created" if owned else "")
        values = [REPO, number, "head", "MERGED", self.now - age]
        if owned:
            values += ["worker", "machine", self.now - 1000]
        self.db.execute(f"INSERT INTO {table} ({columns}) VALUES ({','.join('?' for _ in values)})", values)
        self.db.execute("INSERT INTO pr_loc VALUES (?,?,?,?,?,?)", (REPO, number, "head", loc, 0, self.now))
        self.event("pr_activity", repository=REPO, pr=number, activity="fix")

    def cost(self, identity, number, phase, value, *, rid=None, at=None, activity=True, worker="worker"):
        at = self.now - 200 if at is None else at
        rid = rid or identity
        self.event("round_started", round_id=rid, worker=worker)
        self.db.execute(
            "UPDATE rounds SET started=?,finished=?,kind=?,outcome='completed' WHERE id=?", (at - 1, at + 2, phase, rid)
        )
        context = dict(round_id=rid, repository=REPO, pr=number)
        event = dict(
            type="admit",
            id=identity,
            started=at,
            worker=worker,
            phase=phase,
            model="m",
            estimate=str(value),
            status="active",
        )
        if activity:
            event["activity"] = context
        for stamp, e in ((at, event), (at + 1, dict(type="settle", id=identity, cost=str(value), outcome="completed"))):
            self.ledger.append(dict(version=1, seq=len(self.ledger) + 1, timestamp=stamp, events=[e]))

    def reviews(self, number, local, total, *, rid, archived=True):
        runs = [f"{number}-run-{n}" for n in range(total)]
        if archived:
            for index, run in enumerate(runs):
                path = self.root / "archive" / "records" / "rounds" / str(number) / f"round-{index}.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    json.dumps(
                        dict(
                            repo=REPO,
                            pr=number,
                            arm="production",
                            run_ids=[run],
                            ts=datetime.fromtimestamp(self.now - 190, UTC).isoformat(),
                        )
                    )
                )

    def prepare(self):
        path = self.root / "budget" / "events.jsonl"
        path.parent.mkdir(exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in self.ledger))
        activity_costs.prepare(self.db, self.now, lambda _: "machine")
        attr.prepare(self.db, self.now)
        return a._summary(self.db, self.now)

    def archive_count(self, number):
        rows = [
            json.loads(r[0])
            for r in self.db.execute(
                "SELECT payload FROM review_archive_records WHERE repo=? AND number=?", (REPO, number)
            )
        ]
        return len({r["review"] for r in rows if r and r["review"]})

    def example(self):
        self.pr(1, 15000)
        self.pr(2, 10000, owned=False)
        self.cost("author", 1, "roadmap", 10)
        self.cost("review-own", 1, "review", 7)
        for index, amount in enumerate([3, 3, 3, 3, 3, 5]):
            self.cost(f"review-other-{index}", 2, "review", amount)
        self.reviews(1, 1, 3, rid="review-own")
        self.reviews(2, 6, 24, rid="review-other")

    def test_worked_example_uses_measured_shares(self):
        self.example()
        summary = self.prepare()
        expected = Decimal(15000) * 17 / 31 + Decimal(10000) * 20 / (80 + Decimal(10000) * 10 / 15000)
        for row in summary["costs"]["windows"].values():
            self.assertAlmostEqual(Decimal(row["attributed_loc"]), expected)
            self.assertEqual(Decimal(row["estimated_usd"]), 37)
            self.assertEqual(row["attribution_known_prs"], 2)
            self.assertEqual(row["attribution_missing_prs"], 0)
            self.assertAlmostEqual(Decimal(activity_summary.attributed_rate(row)), 37 / expected)
            self.assertEqual(row["landed_loc_added"], 15000)

    def test_host_and_machine_totals_name_landed_prs_for_fleet_deduplication(self):
        self.example()
        self.pr(3, 15000)
        self.cost("author-3", 3, "roadmap", 10)
        self.reviews(3, 0, 3, rid="unused", archived=False)
        # Worked on here but with no linked cost: no attribution record.
        self.pr(5, 100, owned=False)
        # Landed two days ago: in the 7d and total windows only.
        self.pr(6, 100, owned=False, age=2 * 86400)
        self.prepare()
        # An authored landed PR that has no attribution record yet is still named.
        self.db.execute(
            "INSERT INTO prs (repo,number,head,state,landed,worker,scope,created) VALUES (?,?,?,?,?,?,?,?)",
            ("other/repo", 9, "head", "MERGED", self.now - 50, "worker", "machine", self.now - 1000),
        )
        for summary in (a._summary(self.db, self.now), a._summary(self.db, self.now, "scope", "machine")):
            for window, row in summary["costs"]["windows"].items():
                missing = [3, 5] + ([] if window == "24h" else [6])
                self.assertEqual(
                    row["attribution_prs"], dict(known={REPO: [1, 2]}, missing={REPO: missing, "other/repo": [9]})
                )
                self.assertEqual(row["attribution_known_prs"], 2)
                self.assertEqual(row["attribution_missing_prs"], len(missing) + 1)
        worker = a._summary(self.db, self.now, "worker", "worker")
        self.assertNotIn("attribution_prs", worker["costs"]["windows"]["total"])

    def test_fixes_add_credit_and_overhead_and_failed_work_remain_charged(self):
        self.example()
        baseline = Decimal(self.prepare()["costs"]["windows"]["total"]["attributed_loc"])
        self.cost("fix-other", 2, "fix", 3)
        for phase, cost in (("progress", 5), ("bump", 7), ("roadmap", 11)):
            self.cost("overhead-" + phase, None, phase, cost)
        self.ledger[-1]["events"][0]["outcome"] = "failed"
        result = self.prepare()["costs"]["windows"]["total"]
        self.assertEqual(Decimal(result["estimated_usd"]), 63)
        self.assertGreater(Decimal(result["attributed_loc"]), baseline)
        expected = Decimal(15000) * 17 / 31 + Decimal(10000) * 23 / (80 + Decimal(10000) * 10 / 15000)
        self.assertAlmostEqual(Decimal(result["attributed_loc"]), expected)

    def test_no_local_reviews_uses_measured_unit_cost_and_missing_counts_are_unknown(self):
        self.example()
        self.pr(3, 15000)
        self.cost("author-3", 3, "roadmap", 10)
        self.reviews(3, 0, 3, rid="unused")
        result = self.prepare()["costs"]["windows"]["total"]
        self.assertEqual(result["attribution_known_prs"], 3)
        self.pr(4, 15000)
        self.cost("author-4", 4, "roadmap", 10)
        self.reviews(4, 0, 3, rid="unused", archived=False)
        partial = self.prepare()["costs"]["windows"]["total"]
        self.assertEqual(partial["attribution_missing_prs"], 1)
        self.assertEqual(partial["attributed_loc"], result["attributed_loc"])

    def test_historical_review_cost_links_recover_from_existing_native_intervals(self):
        self.example()
        self.pr(3, 15000)
        self.cost("author-3", 3, "roadmap", 10)
        self.cost("old-review", 3, "review", 6, at=self.now - 500, activity=False)
        a._ingest(
            self.db,
            dict(
                version=1,
                id="old-pr-receipt",
                kind="pr_activity",
                at=self.now - 499,
                repository=REPO,
                pr=3,
                worker="worker",
                group="machine",
                activity="review",
            ),
        )
        self.reviews(3, 1, 3, rid="old-review")
        row = self.prepare()["costs"]["windows"]["total"]
        self.assertEqual(row["attribution_known_prs"], 3)
        self.assertEqual(row["attribution_missing_prs"], 0)
        self.assertEqual(Decimal(row["estimated_usd"]), 53)
        work = self.db.execute("SELECT repo,number FROM invocation_work WHERE id='old-review'").fetchone()
        self.assertEqual(tuple(work), (REPO, 3))

    def test_costs_before_window_are_used_but_after_landing_do_not_inflate_credit(self):
        self.example()
        self.ledger[0]["timestamp"] -= 2 * 86400
        self.ledger[0]["events"][0]["started"] -= 2 * 86400
        self.ledger[1]["timestamp"] -= 2 * 86400
        self.cost("after-land", 1, "fix", 100, at=self.now - 10)
        row = self.prepare()["costs"]["windows"]["24h"]
        self.assertEqual(Decimal(row["estimated_usd"]), 127)
        expected = Decimal(15000) * 17 / 31 + Decimal(10000) * 20 / (80 + Decimal(10000) * 10 / 15000)
        self.assertAlmostEqual(Decimal(row["attributed_loc"]), expected)

    def test_closed_unmerged_and_open_prs_never_supply_credit(self):
        self.example()
        self.db.execute("UPDATE pr_observations SET landed=NULL,state='CLOSED' WHERE number=2")
        self.db.execute("UPDATE prs SET landed=NULL,state='OPEN' WHERE number=1")
        row = self.prepare()["costs"]["windows"]["total"]
        self.assertEqual(Decimal(row["attributed_loc"]), 0)
        self.assertEqual(Decimal(row["estimated_usd"]), 37)

    def test_archive_reads_are_bounded_cached_deduplicated_and_filter_shadow(self):
        self.example()
        directory = self.root / "archive" / "records" / "rounds" / "1"
        row = json.loads((directory / "round-0.json").read_text())
        (directory / "duplicate.json").write_text(json.dumps(row))
        (directory / "shadow.json").write_text(json.dumps({**row, "arm": "shadow:experiment", "run_ids": ["shadow"]}))
        with patch.object(attr, "MAX_RECORDS", 1):
            attr.prepare_reviews(self.db, self.now)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM review_archive_records").fetchone()[0], 1)
        with patch.object(attr, "read_record", wraps=attr.read_record) as read:
            attr.prepare_reviews(self.db, self.now + 301)
            self.assertEqual(read.call_count, len(list((self.root / "archive").rglob("*.json"))) - 1)
        self.assertEqual(self.archive_count(1), 3)
        with patch.object(attr, "read_record", side_effect=AssertionError("warm record reparsed")):
            attr.prepare_reviews(self.db, self.now + 602)

    def git_archive(self, *args):
        env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        }
        return subprocess.run(
            ["git", "-C", str(self.root / "archive"), *args], check=True, capture_output=True, text=True, env=env
        ).stdout.strip()

    def treeless_archive(self):
        """Commit the archive's records, then drop its working tree as archive sync now leaves it."""
        archive = self.root / "archive"
        if not (archive / ".git" / "objects").is_dir():
            shutil.rmtree(archive / ".git")
            self.git_archive("init", "-q", "-b", "main")
        elif not (archive / ".git" / "index").exists():
            self.git_archive("read-tree", "HEAD")  # keep the earlier records; only add new ones
        self.git_archive("add", "--ignore-removal", "records")
        self.git_archive("commit", "-q", "--allow-empty", "-m", "records")
        head = self.git_archive("rev-parse", "HEAD")
        (archive / ".git" / "FETCH_HEAD").write_text(head + "\tbranch main\n")
        os.utime(archive / ".git" / "FETCH_HEAD", (self.now, self.now))
        shutil.rmtree(archive / "records")
        (archive / ".git" / "index").unlink()

    def test_a_clone_without_a_working_tree_is_read_from_its_git_objects(self):
        self.example()
        self.prepare()
        expected = {n: self.archive_count(n) for n in (1, 2)}
        keys = sorted(r[0] for r in self.db.execute("SELECT path FROM review_archive_records"))
        self.assertTrue(keys)
        self.db.execute("DELETE FROM review_archive_records")
        self.db.execute("UPDATE review_archive_checks SET checked=0,complete=0,fingerprint=''")
        self.treeless_archive()
        self.assertFalse((self.root / "archive" / "records").exists())
        self.assertTrue(attr.git_backed(self.root / "archive"))
        with patch.object(attr, "read_record", side_effect=AssertionError("read a file")):
            attr.prepare_reviews(self.db, self.now + 301)
        self.assertEqual({n: self.archive_count(n) for n in (1, 2)}, expected)
        # Same keys as the file path: switching a clone to no working tree never duplicates a record.
        self.assertEqual(sorted(r[0] for r in self.db.execute("SELECT path FROM review_archive_records")), keys)
        # Warm records are not reread, and each tree object is parsed once per pass, not once per PR.
        self.db.execute("UPDATE review_archive_checks SET checked=0")
        with (
            patch.object(attr, "read_blob", side_effect=AssertionError("warm record reread")),
            patch.object(attr.GitObjects, "get", autospec=True, side_effect=attr.GitObjects.get) as get,
        ):
            attr.prepare_reviews(self.db, self.now + 602)
        specs = [call.args[1] for call in get.call_args_list]
        self.assertEqual(len(specs), len(set(specs)), "an object was read twice in one pass")
        # A record synced later is picked up from the new commit; nothing is ever fetched.
        directory = self.root / "archive" / "records" / "rounds" / "1"
        directory.mkdir(parents=True)
        row = dict(repo=REPO, pr=1, arm="production", run_ids=["1-run-new"])
        row["ts"] = datetime.fromtimestamp(self.now - 190, UTC).isoformat()
        (directory / "later.json").write_text(json.dumps(row))
        self.treeless_archive()
        self.db.execute("UPDATE review_archive_checks SET checked=0")
        attr.prepare_reviews(self.db, self.now + 903)
        self.assertEqual(self.archive_count(1), expected[1] + 1)

    def test_a_linked_worktree_is_read_from_git_not_from_its_files(self):
        self.example()
        self.prepare()
        expected = {n: self.archive_count(n) for n in (1, 2)}
        self.treeless_archive()
        archive = self.root / "archive"
        # On a branch: its ref lives in the common Git directory, not the worktree's own.
        self.git_archive("worktree", "add", "-q", "-b", "linked", str(self.root / "linked"), "HEAD")
        (self.root / "linked" / "records" / "rounds" / "1" / "round-0.json").unlink()  # an edited checkout
        git = attr.git_dir(self.root / "linked")
        (git / "FETCH_HEAD").write_text((archive / ".git" / "FETCH_HEAD").read_text())
        os.utime(git / "FETCH_HEAD", (self.now + 10, self.now + 10))
        self.assertIsNotNone(attr.archive_state(self.root / "linked"), "a valid snapshot, the freshest")
        self.assertTrue(attr.git_backed(self.root / "linked"))
        self.db.execute("INSERT OR IGNORE INTO review_archives VALUES (?,1)", (str(self.root / "linked"),))
        self.db.execute("DELETE FROM review_archive_records")
        self.db.execute("UPDATE review_archive_checks SET checked=0,complete=0,fingerprint=''")
        with patch.object(attr, "read_record", side_effect=AssertionError("read a file")):
            attr.prepare_reviews(self.db, self.now + 301)
        self.assertEqual({n: self.archive_count(n) for n in (1, 2)}, expected)

    def test_a_clone_mid_sync_never_lets_an_outbox_stand_for_the_archive(self):
        self.example()
        self.treeless_archive()
        self.prepare()
        expected = {n: self.archive_count(n) for n in (1, 2)}
        outbox = self.root / "outbox"
        (outbox / "records" / "rounds").mkdir(parents=True)
        self.db.execute("INSERT INTO review_archives VALUES (?,0)", (str(outbox),))
        (self.root / "archive" / ".git" / "FETCH_HEAD").write_text("1" * 40 + "\tbranch main\n")
        self.db.execute("UPDATE review_archive_checks SET checked=0")
        attr.prepare_reviews(self.db, self.now + 301)
        self.assertEqual({n: self.archive_count(n) for n in (1, 2)}, expected)
        sources = self.db.execute("SELECT COUNT(*) FROM review_archive_sources").fetchone()[0]
        self.assertEqual(sources, 1, "a clone between states keeps its last verified fetch")

    def test_an_archive_that_moves_during_a_pass_verifies_nothing_it_scanned(self):
        self.example()
        self.treeless_archive()
        self.prepare()
        real = attr._prepare_reviews

        def push_meanwhile(*args):
            scanned = real(*args)
            self.git_archive("commit", "-q", "--allow-empty", "-m", "pushed meanwhile")
            head = self.git_archive("rev-parse", "HEAD")
            (self.root / "archive" / ".git" / "FETCH_HEAD").write_text(head + "\tbranch main\n")
            return scanned

        self.db.execute("UPDATE review_archive_checks SET checked=0,fingerprint=''")
        # A cached record the scan would drop as stale: it must survive a pass that decides nothing.
        self.db.execute("INSERT INTO review_archive_records VALUES ('elsewhere/x.json','s',?,1,'{}')", (REPO,))
        os.utime(self.root / "archive" / ".git" / "FETCH_HEAD", (self.now + 100, self.now + 100))  # a new fetch
        before = self.db.execute("SELECT * FROM review_archive_checks ORDER BY number").fetchall()
        sources = self.db.execute("SELECT * FROM review_archive_sources").fetchall()
        with patch.object(attr, "_prepare_reviews", side_effect=push_meanwhile):
            attr.prepare_reviews(self.db, self.now + 301)
        self.assertEqual(self.db.execute("SELECT * FROM review_archive_checks ORDER BY number").fetchall(), before)
        self.assertEqual(self.db.execute("SELECT * FROM review_archive_sources").fetchall(), sources)
        self.assertTrue(
            self.db.execute("SELECT 1 FROM review_archive_records WHERE path='elsewhere/x.json'").fetchone()
        )
        # Once the archive holds still, the next pass decides.
        attr.prepare_reviews(self.db, self.now + 602)
        self.assertFalse(
            self.db.execute("SELECT 1 FROM review_archive_records WHERE path='elsewhere/x.json'").fetchone()
        )

    def commit_in(self, clone, at):
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x"}
        env.update(GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@x")
        subprocess.run(
            ["git", "-C", str(clone), "commit", "-q", "--allow-empty", "-m", f"pushed by {clone.name}"],
            check=True,
            env=env,
        )
        head = subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"], capture_output=True, text=True).stdout
        (clone / ".git" / "FETCH_HEAD").write_text(head.strip() + "\tbranch main\n")
        os.utime(clone / ".git" / "FETCH_HEAD", (at, at))

    def test_the_clone_read_holds_every_other_clones_commit(self):
        self.example()
        self.treeless_archive()
        archive, ahead = self.root / "archive", self.root / "ahead"
        shutil.copytree(archive, ahead)
        both = os.pathsep.join(map(str, (archive, ahead)))
        read = []
        real = attr.GitObjects.__init__

        def note(reader, clone, commit):
            read.append(clone)
            real(reader, clone, commit)

        def scan(at):
            read.clear()
            self.db.execute("UPDATE review_archive_checks SET checked=0,fingerprint=''")
            with patch.object(attr.GitObjects, "__init__", note):
                attr.prepare_reviews(self.db, at)
            return tuple(self.db.execute("SELECT MIN(checked), MAX(checked) FROM review_archive_checks").fetchone())

        with patch.dict(os.environ, {"TAUCETI_ACTIVITY_REVIEW_ARCHIVES": both}):
            self.assertEqual(scan(self.now + 301 + attr.ARCHIVE_GRACE)[0], 1e99, "clones that agree settle")
            # `ahead` pushed after `archive` fetched, and `archive` fetched later: `ahead` is read.
            self.commit_in(ahead, self.now - 60)
            os.utime(archive / ".git" / "FETCH_HEAD", (self.now, self.now))
            self.assertEqual(scan(self.now + 602 + attr.ARCHIVE_GRACE)[0], 1e99)
            self.assertEqual(read, [ahead])
            # Diverged histories: nothing is decided, source times included.
            self.commit_in(archive, self.now + 10)
            sources = self.db.execute("SELECT * FROM review_archive_sources ORDER BY path").fetchall()
            self.assertEqual(scan(self.now + 903 + attr.ARCHIVE_GRACE), (0, 0))
            self.assertEqual(self.db.execute("SELECT * FROM review_archive_sources ORDER BY path").fetchall(), sources)

    def test_while_a_clone_is_mid_sync_nothing_read_is_verified_or_pruned(self):
        self.example()
        self.treeless_archive()
        self.prepare()
        archive, other = self.root / "archive", self.root / "other"
        shutil.copytree(archive, other)
        (other / ".git" / "FETCH_HEAD").write_text("1" * 40 + "\tbranch main\n")  # mid-sync, just now
        partial = self.root / "partial"
        (partial / ".git").mkdir(parents=True)  # an interrupted clone: no HEAD, no FETCH_HEAD
        self.db.execute("INSERT INTO review_archive_records VALUES ('elsewhere/x.json','s',?,1,'{}')", (REPO,))
        records = self.db.execute("SELECT COUNT(*) FROM review_archive_records").fetchone()[0]
        self.db.execute("UPDATE review_archive_checks SET checked=0,fingerprint=''")
        both = os.pathsep.join(map(str, (archive, other, partial)))
        with patch.dict(os.environ, {"TAUCETI_ACTIVITY_REVIEW_ARCHIVES": both}):
            attr.prepare_reviews(self.db, self.now + 301 + attr.ARCHIVE_GRACE)
        self.assertEqual(self.db.execute("SELECT MAX(complete) FROM review_archive_checks").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM review_archive_records").fetchone()[0], records)
        # Each PR read still moves to the back of the queue, so later ones are reached.
        self.assertGreater(self.db.execute("SELECT MIN(checked) FROM review_archive_checks").fetchone()[0], 0)
        # Stuck far longer than a sync takes: no longer holds the others back.
        stale = time.time() - 2 * attr.MID_SYNC
        for name in ("HEAD", "FETCH_HEAD"):
            os.utime(other / ".git" / name, (stale, stale))
        self.db.execute("UPDATE review_archive_checks SET checked=0,fingerprint=''")
        with patch.dict(os.environ, {"TAUCETI_ACTIVITY_REVIEW_ARCHIVES": both}):
            attr.prepare_reviews(self.db, self.now + 602 + attr.ARCHIVE_GRACE)
        self.assertEqual(self.db.execute("SELECT MIN(complete) FROM review_archive_checks").fetchone()[0], 1)

    def test_file_based_checks_are_verified_once_against_git(self):
        self.example()
        self.prepare()
        self.db.execute("UPDATE review_archive_checks SET checked=1e99")
        attr.install(self.db)
        self.assertEqual(self.db.execute("SELECT MAX(checked) FROM review_archive_checks").fetchone()[0], 1e99)
        self.db.execute("DELETE FROM meta WHERE key='attribution-review-archive-git-v1'")
        attr.install(self.db)
        self.assertEqual(self.db.execute("SELECT MAX(checked) FROM review_archive_checks").fetchone()[0], 0)

    def test_a_half_removed_tree_is_read_from_git_not_from_its_leftover_files(self):
        self.example()
        self.prepare()
        expected = {n: self.archive_count(n) for n in (1, 2)}
        self.treeless_archive()
        # Cleanup removed the index, then only some files: one PR's directory is left, empty.
        (self.root / "archive" / "records" / "rounds" / "2").mkdir(parents=True)
        self.db.execute("UPDATE review_archive_checks SET checked=0,complete=0,fingerprint=''")
        attr.prepare_reviews(self.db, self.now + 301)
        self.assertEqual({n: self.archive_count(n) for n in (1, 2)}, expected)

    def test_a_clone_with_its_tree_is_still_read_from_git(self):
        """A tree the cleanup command may be removing mid-pass is never read as the archive."""
        self.example()
        self.prepare()
        expected = {n: self.archive_count(n) for n in (1, 2)}
        self.treeless_archive()
        self.git_archive("checkout", "-q", "-f", "main")  # tree and index back
        shutil.rmtree(self.root / "archive" / "records" / "rounds" / "1")  # removal under way
        self.db.execute("UPDATE review_archive_checks SET checked=0,complete=0,fingerprint=''")
        with patch.object(attr, "read_record", side_effect=AssertionError("read a file")):
            attr.prepare_reviews(self.db, self.now + 301)
        self.assertEqual({n: self.archive_count(n) for n in (1, 2)}, expected)

    def test_a_clone_without_a_head_commit_decides_nothing(self):
        self.example()
        self.prepare()
        expected = {n: self.archive_count(n) for n in (1, 2)}
        self.treeless_archive()
        (self.root / "archive" / ".git" / "refs" / "heads" / "main").write_text("0" * 40 + "\n")
        head = "0" * 40
        (self.root / "archive" / ".git" / "FETCH_HEAD").write_text(head + "\tbranch main\n")
        os.utime(self.root / "archive" / ".git" / "FETCH_HEAD", (self.now, self.now))
        self.db.execute("UPDATE review_archive_checks SET checked=0,complete=0,fingerprint=''")
        attr.prepare_reviews(self.db, self.now + 301)
        self.assertEqual({n: self.archive_count(n) for n in (1, 2)}, expected)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM review_archive_checks WHERE complete").fetchone()[0], 0)

    def test_an_unavailable_tree_object_decides_nothing(self):
        self.example()
        self.prepare()
        expected = {n: self.archive_count(n) for n in (1, 2)}
        self.treeless_archive()
        tree = self.git_archive("rev-parse", "HEAD:records/rounds/1")
        objects = self.root / "archive" / ".git" / "objects"
        (objects / tree[:2] / tree[2:]).unlink()  # a corrupt clone: the PR's tree object is gone
        # Both PRs were verified before; the failed rescan must not leave PR 1 looking verified.
        self.db.execute("UPDATE review_archive_checks SET checked=0,fingerprint=''")
        attr.prepare_reviews(self.db, self.now + 301)
        self.assertEqual(self.archive_count(1), expected[1])
        rows = dict(self.db.execute("SELECT number, complete FROM review_archive_checks"))
        self.assertEqual(rows[1], 0)
        self.assertEqual(rows[2], 1, "the unreadable PR defers only itself")

    def test_a_clone_missing_its_object_store_decides_nothing(self):
        self.example()
        self.prepare()
        expected = {n: self.archive_count(n) for n in (1, 2)}
        self.treeless_archive()
        shutil.rmtree(self.root / "archive" / ".git" / "objects")
        (self.root / "archive" / "records" / "rounds" / "2").mkdir(parents=True)  # leftover tree
        self.assertTrue(attr.git_backed(self.root / "archive"))
        # Both PRs were verified before. Each failed pass marks the PR it tried unverified and moves
        # it to the back of the queue, so the next pass reaches the other one.
        self.db.execute("UPDATE review_archive_checks SET checked=0,fingerprint=''")
        attr.prepare_reviews(self.db, self.now + 301)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM review_archive_checks WHERE complete").fetchone()[0], 1)
        attr.prepare_reviews(self.db, self.now + 302)
        self.assertEqual({n: self.archive_count(n) for n in (1, 2)}, expected)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM review_archive_checks WHERE complete").fetchone()[0], 0)

    def test_records_come_from_the_validated_commit_not_a_later_local_tip(self):
        self.example()
        self.prepare()
        expected = {n: self.archive_count(n) for n in (1, 2)}
        self.treeless_archive()
        validated = attr.archive_state(self.root / "archive")[1]
        directory = self.root / "archive" / "records" / "rounds" / "1"
        directory.mkdir(parents=True)
        row = dict(repo=REPO, pr=1, arm="production", run_ids=["1-run-unpushed"])
        row["ts"] = datetime.fromtimestamp(self.now - 190, UTC).isoformat()
        (directory / "unpushed.json").write_text(json.dumps(row))
        self.git_archive("read-tree", "HEAD")
        self.git_archive("add", "--ignore-removal", "records")
        self.git_archive("commit", "-q", "-m", "unpushed")
        tip = self.git_archive("rev-parse", "HEAD")
        self.assertNotEqual(tip, validated)
        with patch.object(attr, "archive_state", return_value=(self.now, validated)):
            self.db.execute("UPDATE review_archive_checks SET checked=0,complete=0,fingerprint=''")
            attr.prepare_reviews(self.db, self.now + 301)
        self.assertEqual({n: self.archive_count(n) for n in (1, 2)}, expected)

    def test_an_oversized_record_is_never_buffered(self):
        self.example()
        directory = self.root / "archive" / "records" / "rounds" / "1"
        (directory / "huge.json").write_text(json.dumps(dict(pad="x" * 4096)))
        self.treeless_archive()
        reader = attr.GitObjects(self.root / "archive", None)
        self.addCleanup(reader.close)
        oid = self.git_archive("rev-parse", "HEAD:records/rounds/1/huge.json")
        deadline = attr.time.monotonic() + 30
        self.assertEqual(reader.get(oid, deadline, limit=1024), (oid, "blob", None))
        self.assertIsNone(reader.process)
        head = self.git_archive("rev-parse", "HEAD")
        self.assertEqual(reader.get("HEAD", deadline)[:2], (head, "commit"))  # a fresh reader

    def test_a_git_read_past_the_deadline_decides_nothing(self):
        self.example()
        self.treeless_archive()
        with patch.object(attr, "MAX_SECONDS", 0):
            attr.prepare_reviews(self.db, self.now)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM review_archive_records").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM review_archive_checks WHERE complete").fetchone()[0], 0)

    def test_ambiguous_old_rounds_are_unattributed_and_exact_context_wins(self):
        self.example()
        self.db.execute("INSERT INTO round_prs VALUES ('author',?,1)", (REPO,))
        self.db.execute("INSERT INTO round_prs VALUES ('author',?,2)", (REPO,))
        targets = attr.CostTargets(self.db, self.now)
        session = dict(
            id="legacy", phase="roadmap", worker="worker", started=self.now - 200, activity=dict(round_id="author")
        )
        self.assertEqual(targets.resolve(session)[-2:], (None, None))
        session["activity"].update(repository=REPO, pr=1)
        self.assertEqual(targets.resolve(session)[-2:], (REPO, 1))

    def test_multiple_conversations_in_one_review_pass_count_once(self):
        self.example()
        self.cost("another-conversation", 1, "review", 3, rid="review-own")
        row = self.prepare()["costs"]["windows"]["total"]
        expected = Decimal(15000) * 20 / 40 + Decimal(10000) * 20 / (80 + Decimal(10000) * 10 / 15000)
        self.assertAlmostEqual(Decimal(row["attributed_loc"]), expected)
        self.assertEqual(Decimal(row["estimated_usd"]), 40)

    def test_failed_review_spending_does_not_increase_our_review_count(self):
        self.example()
        baseline = Decimal(self.prepare()["costs"]["windows"]["total"]["attributed_loc"])
        self.cost("failed-review", 1, "review", 20)
        self.db.execute("UPDATE rounds SET outcome='failed' WHERE id='failed-review'")
        row = self.prepare()["costs"]["windows"]["total"]
        self.assertEqual(Decimal(row["estimated_usd"]), 57)
        self.assertEqual(Decimal(row["attributed_loc"]), baseline)

    def test_admission_metadata_survives_ledger_replay_and_projection(self):
        budget = Budget(self.root / "budget", clock=lambda: self.now)
        budget.configure(grant=100)
        with patch.dict(os.environ, {"TAUCETI_ACTIVITY_ROUND_ID": "native-round", "TAUCETI_GITHUB_PR": "42"}):
            context = attr.invocation_context()
            self.assertTrue(budget.admit("invocation", "worker", "model", "fix", activity=context)["allowed"])
        budget.settle("invocation", 7, "failed")
        self.assertEqual(budget.replay()["sessions"]["invocation"]["activity"], context)
        with budget.locked():
            self.assertEqual(budget.current()["sessions"]["invocation"]["activity"], context)

    def test_native_selection_records_target_and_existing_archive_without_new_receipts(self):
        captured = []
        with (
            patch.dict(os.environ, {"TAUCETI_GITHUB_PR": "42"}),
            patch.object(a, "emit", side_effect=lambda kind, **fields: captured.append((kind, fields))),
        ):
            round = a.Round("worker")
            round.select("review")
            round.finish()
        selected = next(fields for kind, fields in captured if kind == "round_selected")
        self.assertEqual(selected["pr"], 42)
        self.assertEqual(selected["review_archive"], str(attr.archive_root()))
        self.assertEqual(
            [kind for kind, _ in captured], ["round_started", "round_selected", "round_finished", "phase_report"]
        )

    def test_archive_retains_only_observed_production_passes_and_tracks_updates(self):
        self.example()
        self.prepare()
        directory = self.root / "archive" / "records" / "rounds" / "1"
        path = directory / "legacy.json"
        path.write_text(
            json.dumps(
                dict(
                    repo=REPO,
                    pr=1,
                    round_id="legacy-1",
                    ran=["check"],
                    ts=datetime.fromtimestamp(self.now - 190, UTC).isoformat(),
                )
            )
        )
        self.db.execute("UPDATE review_archive_checks SET checked=0 WHERE number=1")
        attr.prepare_reviews(self.db, self.now + 301)
        self.assertEqual(self.archive_count(1), 4)
        path.unlink()
        self.db.execute("UPDATE review_archive_checks SET checked=0 WHERE number=1")
        attr.prepare_reviews(self.db, self.now + 602)
        self.assertEqual(self.archive_count(1), 3)

    def test_combined_rate_pools_dollars_and_credit_and_readers_do_no_collection(self):
        self.example()
        summary = self.prepare()
        value = dict(available=True, summary=summary)
        with (
            patch.object(a, "_connect", side_effect=AssertionError("SQL in status")),
            patch.object(attr, "prepare_reviews", side_effect=AssertionError("collection in status")),
            patch.object(attr, "read_record", side_effect=AssertionError("archive in status")),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            combined = activity_summary.combine([value, value])
            activity_summary.display(combined)
        row = combined["summary"]["costs"]["windows"]["total"]
        self.assertAlmostEqual(
            Decimal(row["attributed_loc"]), Decimal(summary["costs"]["windows"]["total"]["attributed_loc"]) * 2
        )
        self.assertEqual(row["attribution_known_prs"], 4)
        self.assertIn("Estimated $ / attributed LOC", out.getvalue())
        older = json.loads(json.dumps(summary))
        for r in older["costs"]["windows"].values():
            for field in list(r):
                if field.startswith(("attribution_", "attributed_")):
                    del r[field]
        row = activity_summary.combine([value, dict(available=True, summary=older)])["summary"]["costs"]["windows"][
            "total"
        ]
        self.assertIsNone(row["attributed_loc"])

    def test_quiet_preparation_does_not_read_history_or_recompute_facts(self):
        self.example()
        self.prepare()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM attribution_dirty").fetchone()[0], 0)
        with (
            patch.object(adapter, "invocation", side_effect=AssertionError("quiet session scan")),
            patch.object(adapter, "fact", side_effect=AssertionError("quiet PR scan")),
            patch.object(adapter, "reports", side_effect=AssertionError("quiet report rebuild")),
            patch.object(attr, "read_record", side_effect=AssertionError("quiet archive read")),
        ):
            attr.prepare(self.db, self.now + 1)

    def test_backfill_is_bounded_and_visible_while_costs_are_fully_charged(self):
        self.example()
        self.prepare()
        for i in range(10):
            self.cost(f"extra-{i}", None, "progress", 1)
        path = self.root / "budget" / "events.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in self.ledger))
        activity_costs.prepare(self.db, self.now, lambda _: "machine")
        with (
            patch.object(adapter, "MAX_SESSIONS", 2),
            patch.object(adapter, "invocation", wraps=adapter.invocation) as process,
        ):
            attr.prepare(self.db, self.now)
        self.assertEqual(process.call_count, 2)
        self.assertLess(
            self.db.execute("SELECT COUNT(*) FROM invocation_work WHERE id LIKE 'extra-%'").fetchone()[0], 10
        )
        row = a._summary(self.db, self.now)["costs"]["windows"]["total"]
        self.assertTrue(row["attribution_preparing"])
        self.assertEqual(Decimal(row["estimated_usd"]), 47)

    def test_archive_behind_our_known_pass_count_is_incomplete(self):
        self.example()
        for i in range(3):
            self.cost(f"extra-own-review-{i}", 1, "review", 1)
        row = self.prepare()["costs"]["windows"]["total"]
        self.assertEqual(row["attribution_missing_prs"], 1)
        self.assertEqual(row["attribution_known_prs"], 1)

    def test_failed_preparation_retains_cache_and_retries_its_dirty_work(self):
        self.example()
        self.prepare()
        before = self.db.execute("SELECT payload FROM attribution_reports ORDER BY subject").fetchall()
        self.cost("new-fix", 2, "fix", 3)
        path = self.root / "budget" / "events.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in self.ledger))
        activity_costs.prepare(self.db, self.now, lambda _: "machine")
        with patch.object(adapter, "reports", side_effect=ValueError("failed publication")):
            with self.assertRaisesRegex(ValueError, "failed publication"):
                attr.prepare(self.db, self.now)
        self.assertEqual(before, self.db.execute("SELECT payload FROM attribution_reports ORDER BY subject").fetchall())
        self.assertGreater(self.db.execute("SELECT COUNT(*) FROM attribution_dirty").fetchone()[0], 0)
        attr.prepare(self.db, self.now)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM attribution_dirty").fetchone()[0], 0)

    def test_stale_full_archive_is_unknown_until_normal_sync_covers_landing(self):
        self.example()
        fetch = self.root / "archive" / ".git" / "FETCH_HEAD"
        os.utime(fetch, (self.now - 500, self.now - 500))
        row = self.prepare()["costs"]["windows"]["total"]
        self.assertEqual(row["attribution_known_prs"], 0)
        self.assertEqual(row["attribution_missing_prs"], 2)
        self.now += 301
        os.utime(fetch, (self.now, self.now))
        row = self.prepare()["costs"]["windows"]["total"]
        self.assertEqual(row["attribution_known_prs"], 2)

    def test_unsynced_local_outbox_reviews_are_unioned_with_full_archive(self):
        self.example()
        path = self.root / "archive" / "records" / "rounds" / "1" / "round-0.json"
        outbox = self.root / "outbox"
        local = outbox / "records" / "rounds" / "1" / "local.json"
        local.parent.mkdir(parents=True)
        local.write_bytes(path.read_bytes())
        path.unlink()
        self.db.execute("INSERT INTO review_archives VALUES (?,0)", (str(outbox),))
        row = self.prepare()["costs"]["windows"]["total"]
        expected = Decimal(15000) * 17 / 31 + Decimal(10000) * 20 / (80 + Decimal(10000) * 10 / 15000)
        self.assertAlmostEqual(Decimal(row["attributed_loc"]), expected)

    def test_worker_shares_use_common_denominators_and_add_up_to_host_credit(self):
        self.example()
        self.cost("peer-fix", 1, "fix", 10, worker="peer")
        summary = self.prepare()
        first = a._summary(self.db, self.now, "worker", "worker")["costs"]["windows"]["total"]
        peer = a._summary(self.db, self.now, "worker", "peer")["costs"]["windows"]["total"]
        self.assertGreater(Decimal(peer["attributed_loc"]), 0)
        self.assertAlmostEqual(
            Decimal(first["attributed_loc"]) + Decimal(peer["attributed_loc"]),
            Decimal(summary["costs"]["windows"]["total"]["attributed_loc"]),
        )

    def test_review_only_worker_uses_host_measured_production_rate(self):
        self.example()
        self.cost("peer-review", 2, "review", 4, worker="peer")
        self.prepare()
        row = a._summary(self.db, self.now, "worker", "peer")["costs"]["windows"]["total"]
        self.assertEqual(row["attribution_known_prs"], 1)
        self.assertGreater(Decimal(row["attributed_loc"]), 0)

    def test_failed_fix_adds_no_credit_and_completed_recovery_counts_as_fix(self):
        self.example()
        baseline = Decimal(self.prepare()["costs"]["windows"]["total"]["attributed_loc"])
        self.cost("bad-fix", 2, "fix", 3)
        self.db.execute("UPDATE rounds SET outcome='failed' WHERE id='bad-fix'")
        row = self.prepare()["costs"]["windows"]["total"]
        self.assertEqual(Decimal(row["attributed_loc"]), baseline)
        self.assertEqual(Decimal(row["estimated_usd"]), 40)
        self.cost("recovered-fix", 2, "recovery", 3)
        row = self.prepare()["costs"]["windows"]["total"]
        self.assertGreater(Decimal(row["attributed_loc"]), baseline)
        self.assertEqual(Decimal(row["estimated_usd"]), 43)

    def test_unpriced_completed_local_review_is_not_imputed_as_outside_work(self):
        self.example()
        self.prepare()
        self.db.execute(
            "INSERT INTO rounds(id,worker,scope,kind,started,finished,outcome) VALUES ('unpriced','peer','machine','review',?,?, 'completed')",
            (self.now - 200, self.now - 190),
        )
        self.db.execute("INSERT INTO invocation_work VALUES ('lost-paid-invocation','review','unpriced',?,1)", (REPO,))
        adapter.fact(self.db, (REPO, 1), self.now)
        adapter.reports(self.db, self.now)
        row = a._summary(self.db, self.now)["costs"]["windows"]["total"]
        self.assertEqual(row["attribution_missing_prs"], 1)
        self.assertEqual(Decimal(row["estimated_usd"]), 37)

    def test_model_free_completed_review_does_not_make_coverage_incomplete(self):
        self.example()
        self.event("round_started", round_id="carry", worker="peer")
        self.db.execute(
            "UPDATE rounds SET started=?,finished=?,kind='review',outcome='completed' WHERE id='carry'",
            (self.now - 200, self.now - 190),
        )
        self.event("round_selected", round_id="carry", repository=REPO, pr=1, round_type="review", worker="peer")
        row = self.prepare()["costs"]["windows"]["total"]
        self.assertEqual(row["attribution_missing_prs"], 0)

    def test_malformed_shared_record_never_escapes_collector(self):
        self.example()
        directory = self.root / "archive" / "records" / "rounds" / "1"
        (directory / "broken.json").write_text(json.dumps(dict(repo=REPO, pr=1, ts=None, run_ids=["x"])))
        row = self.prepare()["costs"]["windows"]["total"]
        self.assertEqual(Decimal(row["estimated_usd"]), 37)
        self.assertEqual(row["attribution_missing_prs"], 1)
        with patch.object(attr, "read_record", side_effect=RecursionError("nested input")):
            attr.prepare_reviews(self.db, self.now + 301)

    def test_failed_archived_local_review_is_not_priced_as_an_outside_review(self):
        self.example()
        baseline = Decimal(self.prepare()["costs"]["windows"]["total"]["attributed_loc"])
        self.cost("bad", 1, "review", 20)
        self.db.execute("UPDATE rounds SET outcome='waiting' WHERE id='bad'")
        directory = self.root / "archive" / "records" / "rounds" / "1"
        (directory / "bad.json").write_text(
            json.dumps(
                dict(
                    repo=REPO,
                    pr=1,
                    round_id="1-archive-round",
                    ts=datetime.fromtimestamp(self.now - 199, UTC).isoformat(),
                    run_ids=["bad-run"],
                )
            )
        )
        self.now += 301
        self.db.execute("UPDATE review_archive_checks SET checked=0 WHERE number=1")
        row = self.prepare()["costs"]["windows"]["total"]
        self.assertEqual(Decimal(row["estimated_usd"]), 57)
        self.assertEqual(Decimal(row["attributed_loc"]), baseline)

    def test_pr_created_by_overlap_fix_is_authoring_despite_declined_selections(self):
        self.pr(1, 1000)
        self.cost("new-pr", None, "overlap-fix", 10)
        self.db.execute("UPDATE prs SET created=? WHERE number=1", (self.now - 199,))
        self.db.execute("INSERT INTO round_prs VALUES ('new-pr',?,999)", (REPO,))
        self.reviews(1, 0, 1, rid="outside")
        self.prepare()
        row = self.db.execute("SELECT phase,repo,number FROM invocation_work WHERE id='new-pr'").fetchone()
        self.assertEqual(tuple(row), ("roadmap", REPO, 1))

    def test_ledger_rebuild_keys_are_backfill_and_active_keys_stay_live(self):
        self.example()
        self.prepare()
        for identity in ("old-1", "old-2", "active"):
            adapter.queue(self.db, "cost", [identity])
        adapter.rebuild_cost_queue(self.db, ["active"])
        keys = set(map(tuple, self.db.execute("SELECT source,key FROM attribution_dirty")))
        self.assertIn(("legacy_cost", '["old-1"]'), keys)
        self.assertNotIn(("cost", '["old-1"]'), keys)
        self.assertIn(("cost", '["active"]'), keys)
        row = a._summary(self.db, self.now)["costs"]["windows"]["total"]
        self.assertTrue(row["attribution_backfilling"])
        self.assertIsNone(activity_summary.attributed_rate(row))

    def test_live_work_is_processed_before_legacy_backfill(self):
        self.example()
        before = Decimal(self.prepare()["costs"]["windows"]["total"]["attributed_loc"])
        for i in range(50):
            adapter.queue(self.db, "legacy_cost", [f"000-history-{i}"])
            adapter.queue(self.db, "legacy_pr", [REPO, 100 + i])
        self.cost("zzz-live-fix", 2, "fix", 3, at=self.now - 150)
        path = self.root / "budget" / "events.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in self.ledger))
        activity_costs.prepare(self.db, self.now, lambda _: "machine")
        with patch.object(adapter, "MAX_SESSIONS", 1), patch.object(adapter, "MAX_FACTS", 1):
            attr.prepare(self.db, self.now)
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM invocation_work WHERE id='zzz-live-fix'").fetchone())
        row = a._summary(self.db, self.now)["costs"]["windows"]["total"]
        self.assertGreater(Decimal(row["attributed_loc"]), before)
        self.assertTrue(row["attribution_preparing"])

    def test_waited_round_requeues_only_sessions_before_the_next_round(self):
        # A session starting with the next round belongs to that round.
        for index, at in enumerate((10, 20, 25, 30, 40)):
            self.db.execute(
                "INSERT INTO cost_sessions(id,worker,scope,started,ordinal,data) VALUES (?,?,?,?,?,'{}')",
                (f"s{index}", "worker", "machine", self.now - 100 + at, index),
            )
        self.db.executemany(
            "INSERT INTO rounds(id,worker,scope,kind,started,finished,outcome) VALUES (?,?,?,?,?,?,?)",
            [
                ("waited", "worker", "machine", "unknown", self.now - 95, None, "waiting"),
                ("later", "worker", "machine", "fix", self.now - 75, None, None),
            ],
        )
        self.db.execute("DELETE FROM attribution_dirty")
        adapter.round_sessions(self.db, "waited", self.now)
        queued = {json.loads(r[0])[0] for r in self.db.execute("SELECT key FROM attribution_dirty")}
        self.assertEqual(queued, {"s0", "s1"})
        self.db.execute("DELETE FROM attribution_dirty")
        adapter.round_sessions(self.db, "later", self.now)
        queued = {json.loads(r[0])[0] for r in self.db.execute("SELECT key FROM attribution_dirty")}
        self.assertEqual(queued, {"s2", "s3", "s4"})

    def test_earlier_backlog_does_not_starve_pr_facts(self):
        self.example()
        self.prepare()
        self.db.execute("DELETE FROM attribution_prs")
        adapter.queue(self.db, "pr", [REPO, 1])
        for i in range(100):
            adapter.queue(self.db, "round", [f"missing-{i}"])
        clock = [0.0]

        def slow_round(*_):
            clock[0] += 0.1  # The round backlog alone would exceed the budget.

        with (
            patch.object(adapter.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(adapter, "round_sessions", side_effect=slow_round),
            patch.object(attr, "prepare_reviews"),
        ):
            adapter.prepare(self.db, self.now)
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM attribution_prs WHERE number=1").fetchone())
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM attribution_dirty WHERE source='round'").fetchone())

    def test_cached_shared_counters_work_without_any_local_archive(self):
        self.example()
        for number, count in ((1, 3), (2, 24)):
            self.db.execute(
                "INSERT INTO pr_review_counts VALUES (?,?,?,?,?,?,?)",
                (REPO, number, "head", count, self.now, self.now, "scoreboard-round-counters"),
            )
        with (
            patch.object(attr, "archive_fetch", return_value=None),
            patch.object(attr, "read_record", side_effect=AssertionError("unneeded archive read")),
        ):
            row = self.prepare()["costs"]["windows"]["total"]
        expected = Decimal(15000) * 17 / 31 + Decimal(10000) * 20 / (80 + Decimal(10000) * 10 / 15000)
        self.assertAlmostEqual(Decimal(row["attributed_loc"]), expected)
        self.assertEqual(row["attribution_known_prs"], 2)

    def test_counter_measurements_are_bound_to_the_observed_head(self):
        self.example()
        self.db.execute(
            "INSERT INTO pr_review_counts VALUES (?,?,?,?,?,?,?)",
            (REPO, 1, "old-head", 3, self.now, self.now, "scoreboard-round-counters"),
        )
        with patch.object(attr, "archive_fetch", return_value=None):
            row = self.prepare()["costs"]["windows"]["total"]
        self.assertEqual(row["attribution_known_prs"], 0)
        self.assertEqual(row["attribution_missing_prs"], 2)

    def test_cached_head_counter_does_not_require_post_landing_collection(self):
        self.example()
        self.db.execute(
            "INSERT INTO pr_review_counts VALUES (?,?,?,?,?,?,?)",
            (REPO, 1, "head", 1, self.now - 500, self.now, "scoreboard-round-counters"),
        )
        row = self.prepare()["costs"]["windows"]["total"]
        self.assertEqual(row["attribution_known_prs"], 2)
        self.assertEqual(self.archive_count(1), 0)
        self.assertEqual(row["review_counts_observed_at"], self.now - 500)

    def test_large_reports_are_throttled_and_show_pending_evidence(self):
        self.example()
        self.prepare()
        payload = self.db.execute("SELECT payload FROM attribution_prs LIMIT 1").fetchone()[0]
        for number in range(100, 240):
            self.db.execute("INSERT INTO attribution_prs VALUES (?,?,?)", (REPO, number, payload))
        self.cost("new-fix", 2, "fix", 3)
        with patch.object(adapter, "reports", side_effect=AssertionError("premature large recompute")):
            row = self.prepare()["costs"]["windows"]["total"]
        self.assertTrue(row["attribution_preparing"])
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM meta WHERE key='attribution-report-dirty'").fetchone())

    def test_counter_is_at_least_our_observed_local_passes(self):
        self.example()
        self.db.execute(
            "INSERT INTO pr_review_counts VALUES (?,?,?,?,?,?,?)",
            (REPO, 2, "head", 3, self.now, self.now, "scoreboard-round-counters"),
        )
        row = self.prepare()["costs"]["windows"]["total"]
        self.assertEqual(row["attribution_known_prs"], 2)

    def test_older_prepared_fact_shapes_do_not_freeze_reports(self):
        self.example()
        self.prepare()
        for repo, number, payload in self.db.execute("SELECT repo,number,payload FROM attribution_prs").fetchall():
            value = json.loads(payload)
            value["archived_rounds"] = ["old-archive-id"]
            for _, _, work in value["work"]:
                work["attempted"] = {"old-native-id": 12345.0}
            self.db.execute(
                "UPDATE attribution_prs SET payload=? WHERE repo=? AND number=?", (json.dumps(value), repo, number)
            )
        adapter.reports(self.db, self.now)
        self.assertIsNotNone(self.db.execute("SELECT payload FROM attribution_reports LIMIT 1").fetchone())

    def test_counter_only_refresh_reuses_loc_and_parks_old_landings(self):
        self.pr(1, 15000, age=8 * 86400)
        response = dict(
            prs=[
                dict(
                    number=1,
                    state="MERGED",
                    head_sha="head",
                    observed_at=self.now * 1000,
                    landed_at=datetime.fromtimestamp(self.now - 8 * 86400, UTC).isoformat(),
                    lean_loc=None,
                )
            ],
            missing=[],
        )
        with (
            patch.dict(
                os.environ,
                {"TAUCETI_GITHUB_STATE_URL": "https://state.example", "TAUCETI_GITHUB_STATE_TOKEN_FILE": "/not-read"},
            ),
            patch.object(a, "observe", return_value=response) as observe,
            patch.object(a.activity_git, "measure", return_value={}) as measure,
        ):
            a._refresh_prs(self.db, None, self.now, [])
            self.assertEqual(measure.call_args.args[2], [])
            a._refresh_prs(self.db, None, self.now + 3601, [])
            self.assertEqual(observe.call_count, 1)
        self.assertEqual(self.db.execute("SELECT added FROM pr_loc WHERE number=1").fetchone()[0], 15000)
        self.assertIsNone(self.db.execute("SELECT next_at FROM report_pr_refresh WHERE number=1").fetchone()[0])

    def test_history_backfill_does_not_quote_full_spend_over_provisional_credit(self):
        self.example()
        self.prepare()
        adapter.queue(self.db, "legacy_cost", ["author"])
        row = a._summary(self.db, self.now)["costs"]["windows"]["total"]
        self.assertTrue(row["attribution_backfilling"])
        self.assertEqual(Decimal(row["estimated_usd"]), 37)
        self.assertIsNone(activity_summary.attributed_rate(row))
        self.assertEqual(activity_summary.attributed_rate_display(row), "—")

    def test_final_backfill_refresh_bypasses_large_report_throttle(self):
        self.example()
        self.prepare()
        raw = self.db.execute("SELECT payload FROM attribution_prs LIMIT 1").fetchone()[0]
        for number in range(100, 240):
            self.db.execute("INSERT INTO attribution_prs VALUES (?,?,?)", (REPO, number, raw))
        for identity in ("author", "review-own"):
            adapter.queue(self.db, "legacy_cost", [identity])
        with (
            patch.object(adapter, "MAX_SESSIONS", 1),
            patch.object(adapter, "reports", wraps=adapter.reports) as report,
        ):
            attr.prepare(self.db, self.now + 1)
            self.assertEqual(report.call_count, 0)
            row = a._summary(self.db, self.now + 1)["costs"]["windows"]["total"]
            self.assertTrue(row["attribution_backfilling"])
            attr.prepare(self.db, self.now + 2)
            self.assertEqual(report.call_count, 1)
        row = a._summary(self.db, self.now + 2)["costs"]["windows"]["total"]
        self.assertFalse(row["attribution_backfilling"])
        self.assertIsNotNone(activity_summary.attributed_rate(row))

    def test_normal_live_refresh_is_distinct_from_history_backfill(self):
        self.example()
        self.prepare()
        adapter.queue(self.db, "cost", ["new-live-session"])
        row = a._summary(self.db, self.now)["costs"]["windows"]["total"]
        self.assertTrue(row["attribution_preparing"])
        self.assertFalse(row["attribution_backfilling"])
        self.assertIsNotNone(activity_summary.attributed_rate(row))

    def test_empty_scope_does_not_keep_whole_fleet_backfilling(self):
        self.example()
        host = self.prepare()
        empty = a._summary(self.db, self.now, "scope", "queue-only")
        self.assertFalse(empty["costs"]["windows"]["total"]["attribution_backfilling"])
        combined = activity_summary.combine([dict(available=True, summary=host), dict(available=True, summary=empty)])
        row = combined["summary"]["costs"]["windows"]["total"]
        self.assertFalse(row["attribution_backfilling"])
        self.assertIsNotNone(activity_summary.attributed_rate(row))

    def test_unchanged_observation_preserves_freshness_without_requeueing_attribution(self):
        self.pr(1, 15000)
        self.db.execute("UPDATE prs SET landed=NULL,state='OPEN' WHERE number=1")
        response = dict(
            prs=[
                dict(
                    number=1,
                    state="OPEN",
                    head_sha="head",
                    observed_at=self.now * 1000,
                    landed_at=None,
                    lean_loc=dict(head_sha="head", added=15000, deleted=0),
                )
            ],
            missing=[],
        )
        response["prs"][0]["review_passes"] = dict(
            count=2, basis="scoreboard-round-counters", observed_at=self.now * 1000
        )
        with (
            patch.dict(
                os.environ,
                {"TAUCETI_GITHUB_STATE_URL": "https://state.example", "TAUCETI_GITHUB_STATE_TOKEN_FILE": "/not-read"},
            ),
            patch.object(a, "observe", return_value=response),
        ):
            a._refresh_prs(self.db, None, self.now, [])
            self.assertIsNotNone(self.db.execute("SELECT 1 FROM attribution_dirty WHERE source='pr'").fetchone())
            self.db.execute("UPDATE review_archive_checks SET checked=? WHERE number=1", (self.now,))
            self.db.execute("DELETE FROM attribution_dirty")
            response["prs"][0]["observed_at"] = (self.now + 301) * 1000
            a._refresh_prs(self.db, None, self.now + 301, [])
            self.assertEqual(list(self.db.execute("SELECT * FROM attribution_dirty")), [])
            self.assertEqual(
                self.db.execute("SELECT observed FROM pr_loc WHERE number=1").fetchone()[0], self.now + 301
            )
            self.assertEqual(
                self.db.execute("SELECT checked FROM review_archive_checks WHERE number=1").fetchone()[0], self.now
            )
            response["prs"][0]["lean_loc"]["added"] = 16000
            a._refresh_prs(self.db, None, self.now + 602, [])
            self.assertIsNotNone(self.db.execute("SELECT 1 FROM attribution_dirty WHERE source='pr'").fetchone())
            # A changed counter must update even if the PR already has queued work.
            response["prs"][0]["review_passes"] = dict(
                count=3, basis="scoreboard-round-counters", observed_at=self.now * 1000
            )
            errors = []
            a._refresh_prs(self.db, None, self.now + 903, errors)
            self.assertEqual(errors, [])
            self.assertEqual(self.db.execute("SELECT count FROM pr_review_counts WHERE number=1").fetchone()[0], 3)

    def test_unchanged_incomplete_archive_does_not_requeue_but_repaired_record_does(self):
        self.example()
        path = self.root / "archive" / "records" / "rounds" / "1" / "broken.json"
        path.write_text("{broken")
        attr.prepare_reviews(self.db, self.now)
        self.db.execute("DELETE FROM attribution_dirty")
        attr.prepare_reviews(self.db, self.now + 301)
        self.assertEqual(list(self.db.execute("SELECT * FROM attribution_dirty")), [])
        self.assertEqual(
            self.db.execute("SELECT checked FROM review_archive_checks WHERE number=1").fetchone()[0], self.now + 301
        )
        path.unlink()
        attr.prepare_reviews(self.db, self.now + 602)
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM attribution_dirty WHERE source='pr'").fetchone())
        self.assertEqual(self.db.execute("SELECT complete FROM review_archive_checks WHERE number=1").fetchone()[0], 1)

    def test_archive_freshness_requeues_even_when_rescan_finds_identical_records(self):
        self.example()
        fetch = self.root / "archive" / ".git" / "FETCH_HEAD"
        os.utime(fetch, (self.now - 500, self.now - 500))
        result = self.prepare()["costs"]["windows"]["total"]
        self.assertEqual(result["attribution_known_prs"], 0)
        # Force the full-scan path while the immutable JSON records stay unchanged.
        (self.root / "archive" / "records" / "rounds" / "1" / "extra.txt").write_text("non-record")
        self.now += 301
        os.utime(fetch, (self.now, self.now))
        result = self.prepare()["costs"]["windows"]["total"]
        self.assertEqual(result["attribution_known_prs"], 2)

    def test_existing_observation_batch_imports_counters_once_after_landing(self):
        self.pr(1, 15000)
        response = dict(
            prs=[
                dict(
                    number=1,
                    state="MERGED",
                    head_sha="head",
                    observed_at=self.now * 1000,
                    landed_at=datetime.fromtimestamp(self.now - 100, UTC).isoformat(),
                    lean_loc=dict(head_sha="head", added=15000, deleted=0),
                    review_passes=dict(
                        count=3, boards=1, basis="scoreboard-round-counters", observed_at=self.now * 1000
                    ),
                )
            ],
            missing=[],
        )
        with (
            patch.dict(
                os.environ,
                {"TAUCETI_GITHUB_STATE_URL": "https://state.example", "TAUCETI_GITHUB_STATE_TOKEN_FILE": "/not-read"},
            ),
            patch.object(a, "observe", return_value=response) as observe,
        ):
            a._refresh_prs(self.db, None, self.now, [])
            self.assertEqual(observe.call_count, 1)
            a._refresh_prs(self.db, None, self.now + 301, [])
            self.assertEqual(observe.call_count, 1)
        row = self.db.execute("SELECT head,count,checked FROM pr_review_counts WHERE number=1").fetchone()
        self.assertEqual(tuple(row), ("head", 3, self.now))


if __name__ == "__main__":
    unittest.main()
