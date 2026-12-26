#!/usr/bin/env python3
"""One worker per host choosing a progress report, and `plan` reads closed-PR histories through a host label cache."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tauceti_worker import work_units as wu


class HostLockTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.host = Path(tmp.name) / "progress-host"
        for stub in (
            patch.dict(os.environ, {"TAUCETI_PROGRESS_HOST_DIR": str(self.host)}),
            patch.object(wu, "me", return_value="author"),
        ):
            stub.start()
            self.addCleanup(stub.stop)

    def test_second_worker_skips_without_touching_the_claim(self):
        held = wu._progress_host_lock()
        self.assertIsNotNone(held)
        try:
            with (
                patch.object(wu, "_do_progress_claimed") as claimed,
                patch.object(wu, "_claim_call") as run,
            ):
                self.assertIsNone(wu.do_progress(None, None, None, None, None))
            claimed.assert_not_called()
            run.assert_not_called()  # no claim acquire: a busy host does not race the claim ref
        finally:
            os.close(held)

    def test_claim_error_skips_the_round(self):
        # An unreadable claim namespace must not let every idle worker plan at once (29 Nov: 36).
        with (
            patch.dict(os.environ, {"CLAIM_REPO": "fixture/claims"}),
            patch.object(wu, "_do_progress_inner") as inner,
            patch.object(wu, "_claim_call", return_value=subprocess.CompletedProcess([], 2)) as run,
        ):
            self.assertIsNone(wu.do_progress(None, None, None, None, None))
        inner.assert_not_called()
        self.assertEqual([call.args[0][1] for call in run.call_args_list], ["acquire"])  # nothing to release

    def test_held_claim_runs_and_releases(self):
        with (
            patch.dict(os.environ, {"CLAIM_REPO": "fixture/claims"}),
            patch.object(wu, "_do_progress_inner", return_value=7) as inner,
            patch.object(wu, "_claim_call", return_value=subprocess.CompletedProcess([], 0)) as run,
        ):
            self.assertEqual(wu.do_progress(None, None, None, None, None), 7)
        inner.assert_called_once()
        self.assertEqual([call.args[0][1] for call in run.call_args_list], ["acquire", "release"])

    def test_lock_is_released_after_the_round_even_when_it_fails(self):
        with patch.object(wu, "_do_progress_claimed", side_effect=wu.Die("boom")):
            with self.assertRaises(wu.Die):
                wu.do_progress(None, None, None, None, None)
        again = wu._progress_host_lock()
        self.assertIsNotNone(again)
        os.close(again)

    def test_lock_is_not_inherited_by_child_processes(self):
        held = wu._progress_host_lock()
        try:
            self.assertFalse(os.get_inheritable(held))
            probe = (
                "import fcntl,os,sys\n"
                "fd=os.open(sys.argv[1],os.O_WRONLY)\n"
                "try: fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)\n"
                "except BlockingIOError: sys.exit(1)\n"
            )
            # A child cannot take it while this process holds it, so the lock is a real exclusion.
            rc = subprocess.run([sys.executable, "-c", probe, str(self.host / "round.lock")]).returncode
            self.assertEqual(rc, 1)
        finally:
            os.close(held)

    def test_plan_reads_through_the_host_label_cache(self):
        root = self.host.parent / "worker"
        (root / "progress/roadmap/.git").mkdir(parents=True)
        values = {}
        worker = SimpleNamespace(
            cfg=SimpleNamespace(state=root, logdir=root / "logs", checkout=root / "code"),
            counters=SimpleNamespace(
                read=lambda key: values.get(key, 0),
                write=lambda key, value: values.__setitem__(key, value),
                incr=lambda key: values.__setitem__(key, values.get(key, 0) + 1),
            ),
        )
        seen = []

        def run_tool(stage, *args, capture=False, docs_cache=None):
            seen.append((stage, args))
            return subprocess.CompletedProcess([], wu.EX_NOPROGRESS, "", "nothing due")

        with patch.object(wu.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)):
            self.assertIsNone(wu._prepare_progress(worker, run_tool, root / "progress/roadmap", root / "work"))
        stage, args = seen[0]
        self.assertEqual(stage, "plan")
        self.assertEqual(args[args.index("--label-cache") + 1], str(self.host / "label-cache.json"))
        json.dumps(args)  # plain strings only


if __name__ == "__main__":
    unittest.main()
