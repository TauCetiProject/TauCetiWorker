#!/usr/bin/env python3
"""Host-wide whole-environment verification slots (decision 390): the limit, crash release, the
disabled mode, giving up inside the shell budget, and the shared checks' use of a slot."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import io
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from tauceti_worker import verification, verification_resources
from tauceti_worker import verification_slots as slots

# A child that takes a slot, records how many holders it saw, and holds it for HOLD seconds.
HOLDER = textwrap.dedent(
    """
    import os, sys, time
    from pathlib import Path
    sys.path.insert(0, {repo!r})
    from tauceti_worker import verification_slots as slots
    slots.POLL_S = 0.05
    log = Path(sys.argv[1])
    slot = slots.acquire("build", progress=lambda line: None)
    active = log / "active"
    active.mkdir(exist_ok=True)
    mine = active / str(os.getpid())
    mine.touch()
    with (log / "seen").open("a") as seen:
        seen.write(f"{{len(list(active.iterdir()))}}\\n")
    if len(sys.argv) > 2 and sys.argv[2] == "spawn":
        import subprocess
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        (log / "grandchild").write_text(str(child.pid))
    (log / ("held-" + str(os.getpid()))).write_text(str(slot.index))
    time.sleep(float(os.environ.get("HOLD", "0.4")))
    mine.unlink()
    slot.release()
    """
).format(repo=str(REPO))


class Slots(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.directory = self.home / "slots"
        environ = patch.dict(
            os.environ,
            {slots.DIRECTORY_ENV: str(self.directory), slots.LIMIT_ENV: "2"},
        )
        environ.start()
        self.addCleanup(environ.stop)
        os.environ.pop(slots.HELD_ENV, None)
        self.script = self.home / "holder.py"
        self.script.write_text(HOLDER)

    def holder(self, *args, **env):
        return subprocess.Popen(
            [sys.executable, str(self.script), str(self.home), *args],
            env={**os.environ, **env},
            stdout=subprocess.DEVNULL,
            # A grandchild would hold a pipe open after its parent is killed.
            stderr=subprocess.DEVNULL if "spawn" in args else subprocess.PIPE,
            text=True,
        )

    def wait_for(self, predicate, what, limit=30):
        deadline = time.monotonic() + limit
        while not predicate():
            self.assertLess(time.monotonic(), deadline, what)
            time.sleep(0.02)

    def test_limit_parsing(self):
        for value, expected in (
            (None, 6),
            ("", 6),
            ("0", 0),
            (" 3 ", 3),
            ("-1", 6),
            ("six", 6),
        ):
            env = {} if value is None else {slots.LIMIT_ENV: value}
            self.assertEqual(slots.limit(env), expected, value)

    def test_at_most_the_limit_hold_slots_at_once(self):
        processes = [self.holder() for _ in range(6)]
        for p in processes:
            _, err = p.communicate(timeout=120)
            self.assertEqual(p.returncode, 0, err)
        seen = [int(n) for n in (self.home / "seen").read_text().split()]
        self.assertEqual(len(seen), 6)
        self.assertLessEqual(max(seen), 2)
        self.assertEqual(max(seen), 2, "the limit allows two at once")
        self.assertEqual({p.read_text() for p in self.home.glob("held-*")}, {"0", "1"})

    def test_slot_is_freed_when_its_holder_is_killed(self):
        os.environ[slots.LIMIT_ENV] = "1"
        holder = self.holder("spawn", HOLD="60")
        self.addCleanup(lambda: holder.poll() is None and holder.kill())
        self.wait_for(lambda: list(self.home.glob("held-*")), "the holder took no slot")
        grandchild = int((self.home / "grandchild").read_text())

        def kill_grandchild():
            with contextlib.suppress(ProcessLookupError):
                os.kill(grandchild, signal.SIGKILL)

        self.addCleanup(kill_grandchild)
        with self.assertRaises(slots.Busy):
            slots.acquire("build", deadline=time.monotonic() + slots.MIN_RUN_S, progress=lambda _: None)
        holder.send_signal(signal.SIGKILL)
        holder.communicate(timeout=30)
        # The holder's own child still runs: a close-on-exec slot does not pass to it.
        os.kill(grandchild, 0)
        slot = slots.acquire("build", deadline=time.monotonic() + slots.MIN_RUN_S + 5, progress=lambda _: None)
        self.assertIsNotNone(slot)
        self.assertEqual(slot.index, 0)
        slot.release()

    def test_disabled_or_held_by_a_parent_never_waits(self):
        os.environ[slots.LIMIT_ENV] = "1"
        held = slots.acquire("build")
        self.addCleanup(held.release)
        no_wait = time.monotonic() + slots.MIN_RUN_S  # a wait would give up at once
        with patch.dict(os.environ, {slots.LIMIT_ENV: "0"}):
            self.assertIsNone(slots.acquire("build", deadline=no_wait))
        with patch.dict(os.environ, {slots.HELD_ENV: "1"}):
            self.assertIsNone(slots.acquire("build", deadline=no_wait))
        with self.assertRaises(slots.Busy):
            slots.acquire("build", deadline=no_wait, progress=lambda _: None)

    def test_wait_reports_progress_then_gives_up_with_a_rerun_message(self):
        os.environ[slots.LIMIT_ENV] = "1"
        os.environ["TAUCETI_WORKER_ID"] = "worker7"
        held = slots.acquire("module-system")
        self.addCleanup(held.release)
        lines, waits = [], []
        with patch.object(slots, "PROGRESS_S", 0.2), patch.object(slots, "POLL_S", 0.05):
            with self.assertRaises(slots.Busy) as raised:
                slots.acquire(
                    "build",
                    deadline=time.monotonic() + slots.MIN_RUN_S + 1,
                    progress=lines.append,
                    waiting=waits.append,
                )
        self.assertIn("all 1 host verification slots are busy (worker7 module-system 0 min)", lines[0])
        self.assertTrue(any("still waiting" in line and "gives up in" in line for line in lines[1:]), lines)
        self.assertEqual(len(waits), 1)
        self.assertIn("Nothing was checked", str(raised.exception))
        self.assertIn("rerun the same verification command", str(raised.exception))

    def test_a_wake_up_after_the_cutoff_takes_no_slot(self):
        os.environ[slots.LIMIT_ENV] = "1"
        held = slots.acquire("build")
        real_sleep = time.sleep

        def oversleep(_):
            held.release()  # a slot frees, but this waiter wakes after its cutoff
            real_sleep(0.3)

        with patch.object(slots.time, "sleep", side_effect=oversleep), self.assertRaises(slots.Busy):
            slots.acquire("build", deadline=time.monotonic() + slots.MIN_RUN_S + 0.1, progress=lambda _: None)

    def test_wait_without_a_budget_takes_the_slot_once_free(self):
        os.environ[slots.LIMIT_ENV] = "1"
        holder = self.holder(HOLD="1")
        self.wait_for(lambda: list(self.home.glob("held-*")), "the holder took no slot")
        lines = []
        with patch.object(slots, "POLL_S", 0.05):
            slot = slots.acquire("lint", deadline=None, progress=lines.append)
        self.assertIsNotNone(slot)
        slot.release()
        holder.communicate(timeout=30)
        self.assertIn("took host verification slot 0", lines[-1])

    def test_unusable_directory_runs_without_the_limit(self):
        blocker = self.home / "file"
        blocker.write_text("")
        lines = []
        with patch.dict(os.environ, {slots.DIRECTORY_ENV: str(blocker / "slots")}):
            self.assertIsNone(slots.acquire("build", progress=lines.append))
        self.assertIn("runs without the host limit", lines[0])

    def test_default_directory_is_in_the_shared_verification_cache(self):
        env = {"TAUCETI_VERIFY_CACHE_DIR": str(self.home / "cache")}
        self.assertEqual(slots.directory(env), self.home / "cache" / "slots")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TAUCETI_VERIFY_CACHE_DIR", None)
            expected = Path(f"/tmp/tauceti-verification-{os.getuid()}-{verification.machine_key()}") / "slots"
            self.assertEqual(slots.directory({}), expected)

    def test_shared_checks_wait_only_for_whole_environment_phases(self):
        os.environ[slots.LIMIT_ENV] = "1"
        os.environ["TAUCETI_VERIFY_DEADLINE_S"] = str(slots.MIN_RUN_S)
        held = slots.acquire("build")
        self.addCleanup(held.release)
        ran = []
        with (
            patch.object(verification_resources, "_run_shared", side_effect=lambda args: ran.append(args) or 0),
            patch.object(verification_resources, "wait_reason", return_value=None),
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(verification_resources.verify_shared(["sources", "--base", "x"]), 0)
            # Only the phase argument counts, and help (the capability probes) never waits.
            self.assertEqual(verification_resources.verify_shared(["sources", "--modules", "environment"]), 0)
            self.assertEqual(verification_resources.verify_shared(["module-system", "--help"]), 0)
            self.assertEqual(verification_resources.verify_shared(["verify", "--policy", "ordinary"]), 1)
            with patch.dict(os.environ, {slots.HELD_ENV: "1"}):
                self.assertEqual(verification_resources.verify_shared(["environment"]), 0)
        self.assertEqual(
            ran,
            [
                ["sources", "--base", "x"],
                ["sources", "--modules", "environment"],
                ["module-system", "--help"],
                ["environment"],
            ],
        )
        self.assertIn("rerun the same verification command", out.getvalue())


if __name__ == "__main__":
    unittest.main()
