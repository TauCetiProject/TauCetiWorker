#!/usr/bin/env python3
"""The queue publisher's snapshots must pass the live-CI receiver's own frame validation.

The receiver (TauCetiCI `services/live-ci/src/operations-model.ts`) publishes only the public fields
it lists. Until 30 Nov 2026 it rejected a whole snapshot that carried any other: from 27 to 29 Nov the
publisher sent three settings the receiver did not list, and every snapshot was rejected for 42 hours
(https://github.com/TauCetiProject/TauCetiCI/pull/105). The receiver now drops an unlisted field
(never storing or publishing it) and commits the rest, so a failure here about a dropped field is an
early warning that a new field is not shown yet, not a frozen queue view. This module builds
snapshots with the real projection and framing code from a fixture queue and runs the receiver's
validator on every frame.

`tests/fixtures/live-ci/operations-model.ts` is a vendored copy of the receiver's model, not a
second schema: the `live-ci-contract` CI job compares it with TauCetiCI main. A field the
publisher adds must land in the receiver first; then re-vendor the model:

    git -C TauCetiCI show origin/main:services/live-ci/src/operations-model.ts \
        > tests/fixtures/live-ci/operations-model.ts

The vendored copy is TauCetiCI main at `MODEL_REVISION`. Comparing with main rather than the
deployed receiver means a receiver change can pass here before it is deployed: deploy the
receiver (`npm run deploy` in TauCetiCI services/live-ci) before installing a publisher that
needs it. The test checks each frame's shape as the receiver's `queueFrame` does, not the
receiver's assembly or commit of a whole snapshot.

Needs Node 22.18 or later (TypeScript type stripping). Without such a node the module reports a
skip, unless TAUCETI_REQUIRE_NODE=1 (set in CI), when it fails. A node that can strip types but
cannot load the harness or the model is a failure, never a skip.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tauceti_queue import monitoring
from tauceti_queue.fakes import make_controller, run_git
from tauceti_queue.monitoring_protocol import SnapshotPublisher, encode

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "live-ci"
MODEL = FIXTURES / "operations-model.ts"
VALIDATE = FIXTURES / "validate.mjs"
PROJECT = "TauCetiProject/TauCeti"
MODEL_REVISION = "cf8904a7"  # TauCetiCI commit the vendored model was copied from
SOURCE = {"id": "00000000-0000-4000-8000-000000000001", "epoch": 1_764_000_000_000}


def node():
    """The node executable when it can import TypeScript, else None."""
    executable = shutil.which("node")
    if executable is None:
        return None
    probe = subprocess.run([executable, VALIDATE, MODEL, "[]"], input="[]", capture_output=True, text=True, timeout=60)
    return executable if probe.returncode == 0 and probe.stdout.strip() == "[]" else None


NODE = node()


def verdicts(frames, repositories=(PROJECT,)):
    result = subprocess.run(
        [NODE, VALIDATE, MODEL, json.dumps(list(repositories))],
        input=json.dumps(frames),
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        raise AssertionError(f"the receiver model harness failed:\n{result.stderr}")
    return json.loads(result.stdout)


@unittest.skipIf(NODE is None and os.environ.get("TAUCETI_REQUIRE_NODE") != "1", "needs Node 22.18+")
class ReceiverContract(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(NODE, "TAUCETI_REQUIRE_NODE=1 but no node that strips TypeScript types")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.controller, self.github, self.repo, self.clock = make_controller(Path(self.tmp.name))
        self.addCleanup(self.controller.store.close)
        self.root = Path(self.tmp.name)
        for number in (101, 102, 103):
            head = self.github.create_pr(number, {f"TauCeti/P{number}.lean": f"def p{number} := 1\n"})
            self.controller.approve(PROJECT, number, head, "reviewer")
        self.controller.tick()
        # A claimed repair task with recorded progress, and the worker that holds it.
        self.worker = self.root / "worker"
        self.worker.mkdir()
        (self.worker / "worker.json").write_text(
            json.dumps({"worker": "repair-a", "state": "busy", "updated_at": self.clock(), "errors": 0})
        )
        self.github.admins.add("admin-worker")
        head = self.controller._head()
        self.controller._create_task(head, "repair", head["base"], [{"message": "lint"}], self.clock())
        # A released attempt, so the task's claim history lists a release.
        released = self.controller.claim_task("fixture", "admin-worker")
        self.controller.release_task(released.task_id, released.claim_token, "agent_failed", "private detail")
        self.controller.claim_task("fixture", "admin-worker")
        task_id = self.controller.store.rows("tasks")[-1]["id"]
        directory = self.worker / "tasks" / str(task_id)
        directory.mkdir(parents=True)
        (directory / "task.json").write_text(
            json.dumps({"task": {"task_id": str(task_id)}, "state": "agent_running", "updated_at": self.clock()})
        )
        (directory / "outcome.json").write_text(
            json.dumps(
                {
                    "seconds": 20,
                    "agent": [
                        {
                            "attempts": [
                                {
                                    "provider": "codex",
                                    "model": "gpt-6.1",
                                    "estimated_cost_usd": 1.25,
                                    "telemetry": {"usage": {"input_tokens": 321, "output_tokens": 123}},
                                }
                            ]
                        }
                    ],
                }
            )
        )
        # A dispatch policy on the canonical commit.
        self.canonical = self.repo.commit_branch(
            {
                "tauceti.toml": """[services.fleet]
namespace_build_cap = 20
pr_order = ["github", "chris", "namespace"]
staging_order = ["chris", "namespace", "github"]
"""
            },
            "policy",
            push_to="refs/heads/policy",
        )
        run_git(self.repo.clone, "fetch", "-q", "origin", self.canonical)
        self.facts = monitoring.CommitFacts(self.repo.clone)

    def observation(self):
        status = dict(self.controller.status(), canonical_sha=self.canonical)
        return monitoring.project(
            Path(self.controller.store.path),
            status=status,
            clock=self.clock,
            facts=self.facts,
            worker_roots=[self.worker],
            task_observations=monitoring.TaskObservations(),
        )

    def frames(self, observation, publisher=None, max_frame_bytes=6000):
        publisher = publisher or SnapshotPublisher(SOURCE, max_frame_bytes=max_frame_bytes)
        frames, _ = publisher.prepare(observation)
        # The wire form: what `encode` sends is what the receiver parses.
        return [json.loads(encode(frame)) for frame in frames]

    def test_every_frame_of_a_published_snapshot_is_accepted(self):
        observation = self.observation()
        # The fixture must cover what drifted before (the staging switches) and every record and
        # metadata shape the receiver lists, so nested drift cannot pass on an empty collection.
        self.assertTrue(
            {"parallel_check_enabled", "early_staging_enabled", "attested_landing_enabled"}
            <= set(observation["settings"])
        )
        for collection in ("batches", "inputs", "members", "attempts", "tasks", "events", "claims", "workers"):
            self.assertTrue(observation[collection], collection)
        self.assertTrue(any(t.get("progress") for t in observation["tasks"]))
        self.assertTrue(any(t.get("claim_history", {}).get("recent_releases") for t in observation["tasks"]))
        self.assertEqual(observation["dispatch_config"]["revision"], self.canonical)
        frames = self.frames(observation)
        self.assertGreater(len(frames), 1, "a small frame limit exercises multi-frame snapshots")
        self.assertEqual(verdicts(frames), [None] * len(frames))

    def test_a_delta_with_changes_and_a_tombstone_is_accepted(self):
        publisher = SnapshotPublisher(SOURCE)
        first = self.observation()
        frames, proposed = publisher.prepare(first)
        publisher.hashes, publisher.base = proposed, {"epoch": SOURCE["epoch"], "sequence": 1}
        self.clock.advance(60)
        head = self.github.create_pr(104, {"TauCeti/P104.lean": "def p104 := 1\n"})
        self.controller.approve(PROJECT, 104, head, "reviewer")
        self.controller.tick()
        second = self.observation()
        # A record the source says is gone, in a collection it reports complete, becomes a tombstone.
        second["collection_complete"]["events"] = True
        gone = first["events"][0]["id"]
        second["events"] = [e for e in second["events"] if e["id"] != gone]
        delta = self.frames(second, publisher)
        self.assertEqual(delta[0]["base"], {"epoch": SOURCE["epoch"], "sequence": 1})
        changes = [c for frame in delta for c in frame["changes"]]
        self.assertTrue(any(c["value"] is not None for c in changes))
        self.assertIn(("events", gone, None), [(c["collection"], c["id"], c["value"]) for c in changes])
        self.assertEqual(verdicts(delta), [None] * len(delta))

    def test_the_receiver_drops_a_field_it_does_not_list(self):
        # The harness itself: a setting the receiver lacks is named on the last frame.
        observation = self.observation()
        observation["settings"]["not_a_receiver_setting"] = True
        frames = self.frames(observation)
        self.assertEqual(verdicts(frames)[-1], "the receiver will drop field metadata.settings.not_a_receiver_setting")

    def test_the_receiver_still_rejects_an_invalid_listed_field(self):
        observation = self.observation()
        observation["settings"]["parallel_check_enabled"] = "yes"
        frames = self.frames(observation)
        self.assertEqual(verdicts(frames)[-1], "Invalid staging flag")


if __name__ == "__main__":
    unittest.main()
