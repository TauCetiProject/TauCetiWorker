#!/usr/bin/env python3
"""The queue publisher's snapshots must pass the live-CI receiver's own frame validation.

The receiver (TauCetiCI `services/live-ci/src/operations-model.ts`) accepts only the public fields
it lists, and rejects a whole snapshot that carries any other. From 27 to 29 Nov 2026 the publisher
sent three settings the receiver did not list, and every snapshot was rejected for 42 hours
(https://github.com/TauCetiProject/TauCetiCI/pull/105). This module builds snapshots with the real
projection and framing code from a fixture queue and runs the receiver's validator on every frame.

`tests/fixtures/live-ci/operations-model.ts` is a vendored copy of the receiver's model, not a
second schema: the `live-ci-contract` CI job compares it with TauCetiCI main. A field the
publisher adds must land in the receiver first; then re-vendor the model:

    git -C TauCetiCI show origin/main:services/live-ci/src/operations-model.ts \
        > tests/fixtures/live-ci/operations-model.ts

Needs Node 22.18 or later (TypeScript type stripping). Without it the module reports a skip,
unless TAUCETI_REQUIRE_NODE=1 (set in CI), when it fails.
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
from tauceti_queue.fakes import make_controller
from tauceti_queue.monitoring_protocol import SnapshotPublisher, encode

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "live-ci"
MODEL = FIXTURES / "operations-model.ts"
VALIDATE = FIXTURES / "validate.mjs"
PROJECT = "TauCetiProject/TauCeti"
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
        check=True,
    )
    return json.loads(result.stdout)


@unittest.skipIf(NODE is None and os.environ.get("TAUCETI_REQUIRE_NODE") != "1", "needs Node 22.18+")
class ReceiverContract(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(NODE, "TAUCETI_REQUIRE_NODE=1 but no node that strips TypeScript types")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.controller, self.github, self.repo, self.clock = make_controller(Path(self.tmp.name))
        self.addCleanup(self.controller.store.close)
        for number in (101, 102, 103):
            head = self.github.create_pr(number, {f"TauCeti/P{number}.lean": f"def p{number} := 1\n"})
            self.controller.approve(PROJECT, number, head, "reviewer")
        self.controller.tick()

    def observation(self):
        return monitoring.project(
            Path(self.controller.store.path),
            status=self.controller.status(),
            clock=self.clock,
            facts=monitoring.CommitFacts(self.repo.clone),
        )

    def frames(self, observation, publisher=None, max_frame_bytes=4000):
        publisher = publisher or SnapshotPublisher(SOURCE, max_frame_bytes=max_frame_bytes)
        frames, _ = publisher.prepare(observation)
        # The wire form: what `encode` sends is what the receiver parses.
        return [json.loads(encode(frame)) for frame in frames]

    def test_every_frame_of_a_published_snapshot_is_accepted(self):
        observation = self.observation()
        # The fixture must cover what drifted before: every published setting, and every collection.
        self.assertTrue({"parallel_check_enabled", "early_staging_enabled"} <= set(observation["settings"]))
        for collection in ("batches", "inputs", "members", "attempts", "events"):
            self.assertTrue(observation[collection], collection)
        frames = self.frames(observation)
        self.assertGreater(len(frames), 1, "a small frame limit exercises multi-frame snapshots")
        self.assertEqual(verdicts(frames), [None] * len(frames))

    def test_a_delta_after_progress_is_accepted(self):
        publisher = SnapshotPublisher(SOURCE)
        frames, proposed = publisher.prepare(self.observation())
        publisher.hashes, publisher.base = proposed, {"epoch": SOURCE["epoch"], "sequence": 1}
        self.github.complete_runs()
        self.controller.tick()
        delta = self.frames(self.observation(), publisher)
        self.assertEqual(verdicts(delta), [None] * len(delta))

    def test_the_receiver_rejects_a_field_it_does_not_list(self):
        # The harness itself: a setting the receiver lacks fails the last frame, as on 27 Nov.
        observation = self.observation()
        observation["settings"]["not_a_receiver_setting"] = True
        frames = self.frames(observation)
        self.assertEqual(verdicts(frames)[-1], "Unknown public field")


if __name__ == "__main__":
    unittest.main()
