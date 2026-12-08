#!/usr/bin/env python3
"""The Bors-compatible feeds over a ledger with a production-sized history.

Production's ledger holds tens of thousands of inputs, almost all of them landed or cancelled long
ago, and the feeds report a handful of active batches. Covered: the feeds read only the inputs and
batches of the members they report and filter `scope_approvals` in SQL, and their documents are
identical to those of the source before that change (tests/fixtures/feeds_full_read.py), which read
every input and batch; and the HTTP feed cache
serves one computation to a burst of identical requests, recomputes after any committed write, and
never serves a document older than its window.

`python tests/queue_feed_scale.py --benchmark [--inputs N]` builds a ledger of N inputs (default
40000), checks both sources give the same documents over it, and prints the best of three times of
each feed request (snapshot, generation and JSON encoding) for the full-read source and this one.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import argparse
import json
import pathlib
import random
import sys
import tempfile
import threading
import time
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from tauceti_queue import feeds  # noqa: E402

sys.path.insert(0, str(REPO / "tests" / "fixtures"))
from feeds_full_read import FullReadSource  # noqa: E402

TAUCETI = "TauCetiProject/TauCeti"
NATIVE_IDENTITY = json.dumps(
    {"forge": {"kind": "forgejo", "url": "https://forge.example"}, "name": "team/Math", "id": 41},
    sort_keys=True,
    separators=(",", ":"),
)


def sha(rng: random.Random) -> str:
    return "%040x" % rng.getrandbits(160)


def build_ledger(root, *, inputs: int, seed: int = 11):
    """A controller with two live PRs in the queue over a history of about `inputs` inputs.

    The history has landed batches with promoted CI attempts, removed and withdrawn members,
    cancelled inputs, inputs displaced by the emergency lane, native (Forgejo) rows, admin approvals
    in every input state, and members whose input row is gone."""
    from tauceti_queue import fakes

    controller, github, _repo, _clock = fakes.make_controller(root)
    for number in (101, 102):
        head = github.create_pr(number, {f"F{number}.lean": f"{number}\n"})
        evidence = {"kind": "issue_comment", "actor_login": "kim-em", "actor_id": 477956, "admin": True}
        evidence["merge_base_sha"] = "d" * 40
        controller.approve(TAUCETI, number, head, "kim-em", 0, evidence)
    controller.tick()
    controller.tick()

    rng = random.Random(seed)
    store = controller.store
    connection = store._connection
    with store.transaction():
        next_batch = 1 + (connection.execute("SELECT max(id) FROM batches").fetchone()[0] or 0)
        next_input = 1 + (connection.execute("SELECT max(id) FROM inputs").fetchone()[0] or 0)
        batch_rows, input_rows, member_rows, attempt_rows, journal_rows, outbox_rows = [], [], [], [], [], []
        number = 1000
        made = 0
        batch_id = next_batch
        input_id = next_input
        while made < inputs:
            tip, base = sha(rng), sha(rng)
            landed_at = 1_700_000_000 + batch_id * 60.0
            state = "landed" if rng.random() < 0.85 else "removed"
            batch_rows.append((batch_id, TAUCETI, 1, base, tip, 1, state, landed_at - 600, landed_at, "promoted"))
            accepted = []
            for position in range(rng.randint(1, 6)):
                number += 1
                native = rng.random() < 0.03
                head = sha(rng)
                admin = rng.random() < 0.05
                evidence = {"actor_login": f"user{number % 50}", "labels": ["t-algebra"] * (number % 2)}
                if admin:
                    evidence.update(admin=True, actor_id=1000 + number % 7, merge_base_sha=sha(rng))
                input_state = rng.choices(
                    ["landed", "cancelled", "inserted", "waiting", "reserved"], [90, 8, 1, 0.5, 0.5]
                )[0]
                owner = batch_id if rng.random() < 0.9 else batch_id + 1
                input_rows.append(
                    (
                        input_id,
                        TAUCETI,
                        number,
                        NATIVE_IDENTITY if native else "",
                        head,
                        json.dumps(evidence) + " " * rng.randint(0, 1200),
                        f"reviewer{number % 9}",
                        number % 3,
                        input_state,
                        landed_at - 900,
                        owner,
                        landed_at if input_state == "landed" else None,
                        tip if input_state == "landed" else None,
                    )
                )
                removed = int(rng.random() < 0.1)
                gone = rng.random() < 0.01
                member_rows.append(
                    (
                        batch_id,
                        input_id + (10_000_000 if gone else 0),
                        f"{TAUCETI}#{number}",
                        number,
                        NATIVE_IDENTITY if native else "",
                        head,
                        position,
                        landed_at - 800,
                        removed,
                        int(rng.random() < 0.05),
                    )
                )
                if not removed:
                    accepted.append(number)
                input_id += 1
                made += 1
            attempt_head = tip if rng.random() < 0.8 else sha(rng)
            attempt_rows.append((batch_id, 1, attempt_head, base, "main", landed_at - 700, landed_at - 650))
            journal_rows.append(
                (landed_at, "landed", batch_id, json.dumps({"tip": tip, "how": "promoted", "members": accepted}))
            )
            journal_rows.append((landed_at - 700, "dispatched", batch_id, json.dumps({"attempt_id": None})))
            batch_id += 1
        # Loose inputs that never reached a batch: approvals still waiting, and long-cancelled ones.
        for _ in range(inputs // 10):
            number += 1
            evidence = {"admin": True, "actor_id": 9, "merge_base_sha": sha(rng)} if rng.random() < 0.02 else {}
            input_rows.append(
                (input_id, TAUCETI, number, "", sha(rng), json.dumps(evidence), "", 0,
                 rng.choice(["waiting"] + ["cancelled"] * 9), 1_700_000_000.0, None, None, None)
            )  # fmt: skip
            input_id += 1
        connection.executemany(
            "INSERT INTO batches (id, repository, version, base, tip, sealed, state, created_at, landed_at, "
            "landed_how) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            batch_rows,
        )
        connection.executemany(
            "INSERT INTO inputs (id, repository, number, source_identity, head_sha, evidence, reviewer, priority, "
            "state, approved_at, batch_id, landed_at, landed_sha) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            input_rows,
        )
        connection.executemany(
            "INSERT INTO members (batch_id, input_id, source_pr, number, source_identity, accepted_head, position, "
            "added_at, removed, withdrawn) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            member_rows,
        )
        for row in attempt_rows:
            cursor = connection.execute(
                "INSERT INTO ci_attempts (batch_id, batch_version, head_sha, base_sha, base_ref, dispatched_at, "
                "run_created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                row,
            )
            payload = {
                "batch_id": row[0],
                "attempt_id": cursor.lastrowid,
                "tip": row[2],
                "expected_parent": row[3],
                "version": 1,
            }
            outbox_rows.append(
                ("promote", f"promote:{row[0]}", json.dumps(payload), "done", row[5], row[5], "fast-forwarded")
            )
        connection.executemany("INSERT INTO journal (at, kind, batch_id, detail) VALUES (?, ?, ?, ?)", journal_rows)
        connection.executemany(
            "INSERT INTO outbox (kind, key, payload, state, next_attempt_at, created_at, result) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            outbox_rows,
        )
    return controller


def queries(controller):
    """The feed requests production serves, as (name, generator) pairs over a source."""
    active = [r["id"] for r in controller.store.rows("batches", {"state": ["open", "head"]}, order="id")]
    landed = controller.store.row("batches", {"state": "landed"}, order="id DESC")["id"]
    out = [
        ("active-batches", lambda s: feeds.observation_feed(s, TAUCETI, "main", now=1000.0)),
        ("candidates", lambda s: feeds.candidates_feed(s, TAUCETI, "main")),
        ("candidates promoted", lambda s: feeds.candidates_feed(s, TAUCETI, "main", promoted=True)),
        ("candidates batch", lambda s: feeds.candidates_feed(s, TAUCETI, "main", landed)),
    ]
    for batch in active:
        out.append(
            (
                f"active-batches batch_id={batch}",
                lambda s, b=batch: feeds.observation_feed(s, TAUCETI, "main", b, now=1000.0),
            )
        )
    return out


def documents(source_type, controller):
    out = {}
    for name, generate in queries(controller):
        with controller.store.read_snapshot() as store:
            out[name] = json.dumps(generate(source_type(controller, store=store)), sort_keys=True)
    return out


class SameDocuments(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.controller = build_ledger(cls.tmp.name, inputs=12000)

    @classmethod
    def tearDownClass(cls):
        cls.controller.store.close()
        cls.tmp.cleanup()

    def test_documents_match_a_source_that_reads_every_input(self):
        new = documents(feeds.ControllerFeedSource, self.controller)
        old = documents(FullReadSource, self.controller)
        self.assertEqual(new.keys(), old.keys())
        for name in new:
            self.assertEqual(new[name], old[name], name)
        observation = json.loads(new["active-batches"])
        self.assertEqual(feeds.validate_observation(observation), [])
        self.assertEqual(feeds.validate_candidates(json.loads(new["candidates promoted"])), [])
        # The fixture exercises what the comparison is about.
        self.assertGreaterEqual(len(observation["batches"]), 1)
        self.assertGreater(len(observation["outcomes"]), 1000)
        self.assertGreater(len(observation["scope_approvals"]), 10)
        self.assertIn(101, [a["pr"] for a in observation["scope_approvals"]])
        self.assertTrue(json.loads(new["candidates promoted"])["candidates"])

    def test_the_live_store_and_a_snapshot_agree(self):
        for name, generate in queries(self.controller):
            live = json.dumps(generate(feeds.ControllerFeedSource(self.controller)), sort_keys=True)
            with feeds.read_snapshot(feeds.ControllerFeedSource(self.controller)) as snapshot:
                self.assertEqual(live, json.dumps(generate(snapshot), sort_keys=True), name)

    def test_feeds_read_only_the_inputs_they_report(self):
        source = feeds.ControllerFeedSource(self.controller)
        reads = []
        rows = source.store.rows

        def counting(table, where=None, order=None, limit=None):
            found = rows(table, where, order, limit)
            if table == "inputs":
                reads.append(len(found))
            return found

        total = self.controller.store.count("inputs")
        with feeds.read_snapshot(source) as snapshot:
            snapshot.store.rows = counting
            feeds.observation_feed(snapshot, TAUCETI, "main", now=1000.0)
        self.assertGreater(total, 12000)
        self.assertLess(sum(reads), total // 2, reads)


class FeedCacheBehaviour(unittest.TestCase):
    def setUp(self):
        from tauceti_queue import fakes, server

        self.server = server
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.controller, self.github, _repo, _clock = fakes.make_controller(tmp.name)
        self.addCleanup(self.controller.store.close)
        self.now = [100.0]
        self.cache = server.FeedCache(self.controller.store.path, ttl=2.0, clock=lambda: self.now[0])
        self.addCleanup(self.cache.close)
        self.calls = 0

    def compute(self):
        self.calls += 1
        return {"call": self.calls}

    def test_a_repeat_within_the_window_with_no_write_is_served_from_the_cache(self):
        self.assertEqual(self.cache.get("k", self.compute), {"call": 1})
        self.now[0] += 1.9
        self.assertEqual(self.cache.get("k", self.compute), {"call": 1})
        self.assertEqual(self.cache.get("other", self.compute), {"call": 2})

    def test_a_document_is_never_older_than_the_window(self):
        self.cache.get("k", self.compute)
        self.now[0] += 2.0
        self.assertEqual(self.cache.get("k", self.compute), {"call": 2})

    def test_any_committed_write_recomputes(self):
        self.cache.get("k", self.compute)
        self.controller.store.set_setting("anything", 1, "test")
        self.assertEqual(self.cache.get("k", self.compute), {"call": 2})
        self.assertEqual(self.cache.get("k", self.compute), {"call": 2})

    def test_a_failed_computation_is_not_cached(self):
        def fail():
            raise ValueError("no")

        with self.assertRaises(ValueError):
            self.cache.get("k", fail)
        self.assertEqual(self.cache.get("k", self.compute), {"call": 1})

    def test_a_burst_of_identical_requests_computes_once(self):
        started = threading.Event()
        release = threading.Event()

        def slow():
            started.set()
            release.wait(5)
            return self.compute()

        results = []
        threads = [threading.Thread(target=lambda: results.append(self.cache.get("k", slow))) for _ in range(8)]
        threads[0].start()
        started.wait(5)
        for thread in threads[1:]:
            thread.start()
        release.set()
        for thread in threads:
            thread.join(5)
        self.assertEqual(results, [{"call": 1}] * 8)
        self.assertEqual(self.calls, 1)

    def test_an_in_memory_store_is_never_cached(self):
        cache = self.server.FeedCache(":memory:", ttl=2.0, clock=lambda: self.now[0])
        self.assertEqual(cache.get("k", self.compute), {"call": 1})
        self.assertEqual(cache.get("k", self.compute), {"call": 2})

    def test_http_feed_sees_a_write_made_just_before_the_request(self):
        import http.client

        from queue_server import FakeAdapter

        config = self.server.ServerConfig(
            webhook_secret=b"test", repositories={1: TAUCETI}, adapter=FakeAdapter(), host="127.0.0.1", port=0
        )
        srv = self.server.create_server(self.controller, config)
        self.server.serve_in_thread(srv)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def fetch():
            connection = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
            connection.request("GET", "/repositories/1/active-batches?base=main")
            response = connection.getresponse()
            body = json.loads(response.read())
            connection.close()
            return body

        first = fetch()
        self.assertEqual(first["batch_ids"], [])
        self.assertEqual(fetch(), first)
        head = self.github.create_pr(101, {"A.lean": "a\n"})
        self.controller.approve(TAUCETI, 101, head, "reviewer")
        self.controller.tick()
        self.assertTrue(fetch()["batch_ids"])


class Benchmark:
    """Timings for the PR description, not a test: run with --benchmark."""

    @staticmethod
    def time(source_type, controller, repeat: int) -> dict[str, float]:
        out = {}
        for name, generate in queries(controller):
            best = None
            for _ in range(repeat):
                start = time.perf_counter()
                with controller.store.read_snapshot() as store:
                    json.dumps(generate(source_type(controller, store=store)))
                elapsed = time.perf_counter() - start
                best = elapsed if best is None else min(best, elapsed)
            out[name] = best
        return out

    @classmethod
    def main(cls, argv) -> int:
        parser = argparse.ArgumentParser()
        parser.add_argument("--benchmark", action="store_true")
        parser.add_argument("--inputs", type=int, default=40000)
        parser.add_argument("--repeat", type=int, default=3)
        args = parser.parse_args(argv)
        with tempfile.TemporaryDirectory() as tmp:
            controller = build_ledger(tmp, inputs=args.inputs)
            if documents(feeds.ControllerFeedSource, controller) != documents(FullReadSource, controller):
                print("the documents differ from the full-read source's")
                return 1
            print(f"ledger of {controller.store.count('inputs')} inputs; documents identical to the full-read source's")
            before = cls.time(FullReadSource, controller, args.repeat)
            after = cls.time(feeds.ControllerFeedSource, controller, args.repeat)
            for name, seconds in after.items():
                print(
                    f"{name:30s} before {before[name]:6.3f} s  after {seconds:6.3f} s  ({before[name] / seconds:6.1f}x)"
                )
            controller.store.close()
        return 0


if __name__ == "__main__":
    if "--benchmark" in sys.argv:
        raise SystemExit(Benchmark.main(sys.argv[1:]))
    unittest.main()
