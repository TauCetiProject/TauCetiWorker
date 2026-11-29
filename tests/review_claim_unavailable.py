#!/usr/bin/env python3
"""A review whose Git claim cannot be taken waits; it never runs as a possible duplicate.

A claim error means the claim namespace could not be read or written: GitHub unreachable from this
host, or refusing it. Every idle worker on that host sees the same error at the same moment, so
running the paid review anyway lets all of them review the same head. The review instead returns
the preparation-wait status, which retries later without charging the PR.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import tauceti_tools.claims as tool_claims  # noqa: E402

from tauceti_worker import agents  # noqa: E402
from tauceti_worker.constants import EX_CLAIM_COLLISION, REVIEW_PREPARATION_WAIT_EXIT  # noqa: E402


class FakeClaim:
    result = 0

    def __init__(self, *args):
        self.heartbeats = 0
        self.releases = 0
        FakeClaim.last = self

    def acquire(self):
        return FakeClaim.result

    def start_heartbeat(self):
        self.heartbeats += 1

    def release(self):
        self.releases += 1


class ReviewClaimTests(unittest.TestCase):
    def review(self, result):
        FakeClaim.result = result
        w = types.SimpleNamespace(cfg=types.SimpleNamespace(wid="w1"))
        with (
            patch.object(tool_claims, "GitClaim", FakeClaim),
            patch.object(tool_claims, "record_review_start", lambda *a, **k: None),
            patch("tauceti_worker.github.claims_repo", lambda: "fixture/claims"),
            patch.object(agents, "_review_in_bubble", return_value=0) as inner,
        ):
            return agents.review_in_bubble(w, 7, "abc", "claude", None), inner

    def test_claim_error_waits_without_reviewing(self):
        rc, inner = self.review(2)
        self.assertEqual(rc, REVIEW_PREPARATION_WAIT_EXIT)
        inner.assert_not_called()
        self.assertEqual((FakeClaim.last.heartbeats, FakeClaim.last.releases), (0, 0))

    def test_collision_is_unchanged(self):
        rc, inner = self.review(1)
        self.assertEqual(rc, EX_CLAIM_COLLISION)
        inner.assert_not_called()

    def test_held_claim_reviews_and_releases(self):
        rc, inner = self.review(0)
        self.assertEqual(rc, 0)
        inner.assert_called_once()
        self.assertEqual((FakeClaim.last.heartbeats, FakeClaim.last.releases), (1, 1))


if __name__ == "__main__":
    unittest.main()
