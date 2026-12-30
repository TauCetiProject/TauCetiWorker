"""Between-rounds relinking: the build-tree lock, the stop handshake, and the child a loop or a
single round starts."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import fcntl
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from canonical_store import fake_hashes, module

from tauceti_worker import background_relink as background
from tauceti_worker import cache_storage, canonical_store, expanded_cache

# A stand-in pass: holds the lock under the real command line, records its pid like the child, and
# exits on SIGTERM unless told to ignore it.
HOLDER = r"""
import fcntl, os, signal, sys, time
state, ignore = sys.argv[3], sys.argv[4] == "ignore"
fd = os.open(os.path.join(state, "build-tree.lock"), os.O_CREAT | os.O_RDWR, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
os.ftruncate(fd, 0)
os.write(fd, f"{os.getpid()}\n".encode())
signal.signal(signal.SIGTERM, signal.SIG_IGN if ignore else (lambda *_: sys.exit(0)))
print("held", flush=True)
time.sleep(60)
"""


# A round in its own process: the real round context, build-tree lock and round end, but no agent.
# It inherits this test's isolated environment.
ROUND = r"""
import os, signal, sys
from pathlib import Path
from types import SimpleNamespace
from tauceti_worker import background_relink, canonical_store
from tauceti_worker.config import set_log_file
from tauceti_worker.round import RoundContext

state, checkout, logs, how = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
set_log_file(logs)
if how == "busy":
    canonical_store.writers = lambda path: [1]
if how == "unspawnable":
    background_relink.sys.executable = "/nonexistent/python"
with RoundContext(SimpleNamespace(wid="w1", state=state, checkout=checkout), record_activity=False):
    if how != "unlocked":
        assert background_relink.stop(state)
    if how == "idle":
        sys.exit(0)  # No work: no agent ran.
    os.environ["TAUCETI_PUSH_REF"] = "round-only"
    env = dict(os.environ)
    canonical_store.boundary(checkout, env, phase="prepare")
    report = canonical_store.boundary(checkout, env, phase="round-end")
    background_relink.after_round_end(checkout, env, report)
    if how == "crash":
        raise RuntimeError("the round failed after its agent")
    if how == "terminated":
        os.kill(os.getpid(), signal.SIGTERM)
"""


@unittest.skipUnless(background.supported(), "the stop handshake reads /proc")
class SingleRound(unittest.TestCase):
    """`tauceti work` without `--loop`: the round itself starts the pass it deferred."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(os.path.realpath(self.tmp.name))
        self.state, self.checkout, self.logs = root / "state" / "w1", root / "checkout", root / "logs"
        self.state.mkdir(parents=True)
        self.requests = self.state / background.REQUESTS
        self.setup = self.checkout / ".lake/build/ir/TauCeti/A.setup.json"  # Only a complete pass deletes it.
        pool = root / "pool"
        environment = patch.dict(
            os.environ,
            {
                "HOME": str(root / "home"),
                "LAKE_CACHE_DIR": str(root / "store"),
                "TAUCETI_BUILD_CACHE_ROOT": str(pool),
                "TAUCETI_ROUND_WORKTREES": "0",
                "TAUCETI_LAKE_PRUNE": "0",
                "TAUCETI_RELINK_SLOTS": "1",
                "PYTHONPATH": os.pathsep.join(str(Path(__file__).resolve().parents[n]) for n in (0, 1)),
            },
        )
        environment.start()
        self.addCleanup(environment.stop)
        for name in (background.LOOP_ROUND, "TAUCETI_LOG_FILE", "TAUCETI_CONSOLE_LOG_FILE"):
            os.environ.pop(name, None)
        cache_storage.initialize(pool)
        module(self.checkout, "TauCeti.A", "same")
        # Shared already, so later passes need no Lake to hash anything.
        with (
            patch.object(expanded_cache, "native", lambda *a, **k: Path("helper")),
            patch.object(expanded_cache, "hashes", fake_hashes),
        ):
            report = canonical_store.relink(self.checkout, None, pool)
        self.assertEqual(report.get("published_local"), 5, report)
        self.setup.write_text("{}")
        self.slot = canonical_store.store(pool) / "slots" / "slot-0.lock"
        self.addCleanup(self.reap)

    def reap(self):
        for pid in self.children():
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        self.wait(lambda: not self.children())

    def children(self):
        """Passes on this test's state, whoever their parent is."""
        found = []
        for entry in Path("/proc").glob("[0-9]*"):
            with contextlib.suppress(OSError):
                argv = (entry / "cmdline").read_bytes().split(b"\0")
                if background.COMMAND.encode() in argv and str(self.state).encode() in argv:
                    found.append(int(entry.name))
        return found

    def wait(self, condition):
        deadline = time.monotonic() + 60
        while not condition():
            self.assertLess(time.monotonic(), deadline, "timed out")
            time.sleep(0.05)

    def start_round(self, how="work", **env):
        # Its own session, like a terminal's; pipes, so a child that kept them would hang the read.
        process = subprocess.Popen(
            [sys.executable, "-c", ROUND, str(self.state), str(self.checkout), str(self.logs), how],
            env=os.environ | env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        self.addCleanup(process.stdout.close)
        self.addCleanup(lambda: process.poll() is None and (process.kill(), process.wait()))
        return process

    def finish_round(self, process):
        output, _ = process.communicate(timeout=60)
        return subprocess.CompletedProcess(process.args, process.returncode, output)

    def round(self, how="work", **env):
        return self.finish_round(self.start_round(how, **env))

    @contextlib.contextmanager
    def held_slot(self):
        """Keep every pass waiting for its turn, holding the build-tree lock."""
        with self.slot.open("a+") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            yield

    def deferred(self):
        return json.loads(self.requests.read_text())[str(self.checkout)]["deferred"]

    def locked(self):
        with (self.state / background.LOCK).open("a+") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            return False

    def test_the_pass_outlives_the_round_and_finishes(self):
        with self.held_slot():
            result = self.round()
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn("relinking continues in the background", result.stdout)
            self.assertNotIn(" outputs, ", result.stdout)  # The round itself relinked nothing.
            self.wait(self.locked)  # The round let the lock go before the child asked for it.
            (pid,) = self.children()
            self.assertEqual(os.getsid(pid), pid)
            self.assertEqual(os.readlink(f"/proc/{pid}/cwd"), str(self.state))
            self.assertEqual(os.readlink(f"/proc/{pid}/fd/0"), os.devnull)
            log = next(self.logs.glob("work-*.log"))
            self.assertEqual({os.readlink(f"/proc/{pid}/fd/{fd}") for fd in (1, 2)}, {str(log)})
            self.assertNotIn(b"TAUCETI_PUSH_REF=", Path(f"/proc/{pid}/environ").read_bytes())
            self.assertTrue(self.setup.exists())
        self.wait(lambda: not self.children())
        self.assertFalse(self.setup.exists())
        self.assertFalse(self.requests.exists())
        self.assertIn("canonical store (between rounds): 5 outputs, 5 shared", log.read_text())

    def test_every_exit_starts_the_pass(self):
        for how, code in (("crash", 1), ("terminated", 143)):
            with self.subTest(how):
                self.setup.write_text("{}")
                result = self.round(how)
                self.assertEqual(result.returncode, code, result.stdout)
                self.assertIn("relinking continues in the background", result.stdout)
                self.wait(lambda: not self.children())
                self.assertFalse(self.setup.exists())

    def test_the_next_round_stops_the_pass_and_the_fourth_relinks_itself(self):
        with self.held_slot():
            for count in range(1, background.MAX_DEFERRED + 1):
                result = self.round()  # From the second on, its `stop()` ends the previous pass.
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertEqual("stopped the between-rounds relink" in result.stdout, count > 1, result.stdout)
                self.assertEqual(self.deferred(), count)
                self.wait(self.locked)
                self.assertEqual(len(self.children()), 1)
            # The fourth stops the third's pass, then waits for the slot this test lets go.
            fourth = self.start_round()
            self.wait(lambda: not self.children())
        result = self.finish_round(fourth)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("stopped the between-rounds relink", result.stdout)
        self.assertIn("canonical store (round-end): 5 outputs, 5 shared", result.stdout)
        self.assertNotIn("in the background", result.stdout)
        self.assertEqual(self.deferred(), 0)
        self.assertEqual(self.children(), [])

    def test_no_pass_is_started_unless_this_round_deferred_one(self):
        marker = self.checkout / ".lake" / canonical_store.IN_PROGRESS
        cases = (
            ("idle", {}, False),
            ("busy", {}, False),  # Not quiescent: the next round checks the tree before its agent.
            ("unlocked", {}, True),
            ("work", {"TAUCETI_BACKGROUND_RELINK": "0"}, True),
            ("work", {background.LOOP_ROUND: "1"}, False),  # Its loop starts the pass.
        )
        for how, env, relinked in cases:
            with self.subTest(how, **env), self.held_slot() if not relinked else contextlib.nullcontext():
                result = self.round(how, **env)
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertNotIn("in the background", result.stdout)
                self.assertEqual("canonical store (round-end): 5 outputs" in result.stdout, relinked, result.stdout)
                self.assertEqual(self.children(), [])
                self.assertEqual(marker.exists(), how == "busy")
                marker.unlink(missing_ok=True)
                self.requests.unlink(missing_ok=True)

    def test_a_pass_that_cannot_start_stays_requested(self):
        result = self.round("unspawnable")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("between-rounds relink not started", result.stdout)
        self.assertNotIn("in the background", result.stdout)
        self.assertEqual(self.deferred(), 1)
        self.assertFalse(self.locked())


@unittest.skipUnless(background.supported(), "the stop handshake reads /proc")
class BackgroundRelink(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(os.path.realpath(self.tmp.name)) / "state" / "w1"
        self.state.mkdir(parents=True)
        (self.state / "round.lock").touch()
        held = patch.dict(background._HELD, clear=True)
        held.start()
        self.addCleanup(self.release)
        self.addCleanup(held.stop)

    def release(self):
        for fd in background._HELD.values():
            os.close(fd)

    def holder(self, *, command=background.COMMAND, ignore=False):
        process = subprocess.Popen(
            [sys.executable, "-c", HOLDER, command, "--state-dir", str(self.state), "ignore" if ignore else "stop"],
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(lambda: process.poll() is None and process.kill())
        self.assertEqual(process.stdout.readline().strip(), "held")
        return process

    def test_a_round_stops_the_pass_and_keeps_the_lock(self):
        process = self.holder()
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(err):
            self.assertTrue(background.stop(self.state / "sources" / "abc"))  # A source's state.
        self.assertEqual(process.wait(5), 0)
        self.assertIn("stopped the between-rounds relink", err.getvalue())
        self.assertIn(str(self.state), background._HELD)
        fd = os.open(self.state / background.LOCK, os.O_RDWR)
        with self.assertRaises(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # No pass can start while the round runs.
        os.close(fd)
        self.assertTrue(background.stop(self.state))  # Idempotent within the round.

    def test_a_pass_that_ignores_the_request_is_killed(self):
        process = self.holder(ignore=True)
        with (
            patch.object(background, "STOP_WAIT", 0.5),
            contextlib.redirect_stderr(io.StringIO()),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertTrue(background.stop(self.state))
        self.assertEqual(process.wait(5), -9)

    def test_an_unknown_holder_is_never_signalled(self):
        process = self.holder(command="something-else")
        with (
            patch.object(background, "STOP_WAIT", 0.5),
            patch.object(background, "KILL_WAIT", 0.5),
            contextlib.redirect_stderr(io.StringIO()),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertFalse(background.stop(self.state))
            with background.paused(self.state) as idle:
                self.assertFalse(idle)
        self.assertIsNone(process.poll())
        self.assertNotIn(str(self.state), background._HELD)

    def test_a_holder_that_cannot_be_signalled_still_times_out(self):
        process = self.holder()
        started = time.monotonic()
        with (
            patch.object(background, "STOP_WAIT", 0.3),
            patch.object(background, "KILL_WAIT", 0.3),
            patch.object(background, "_signal", side_effect=PermissionError(1, "denied")),
            contextlib.redirect_stderr(io.StringIO()),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertFalse(background.stop(self.state))
        self.assertLess(time.monotonic() - started, 5)
        self.assertIsNone(process.poll())

    def test_an_interrupted_round_tree_is_never_relinked_between_rounds(self):
        checkout = self.state.parent.parent / "a" / "TauCeti"
        background.parked(checkout).mkdir(parents=True)
        (background.parked(checkout) / ".tauceti-round-in-progress").touch()
        (self.state / background.REQUESTS).write_text(json.dumps({str(checkout): dict(env={})}))
        calls = []
        with patch("tauceti_worker.canonical_store.between_rounds", lambda *a, **k: calls.append(a) or {}):
            background.main(str(self.state))
        self.assertEqual(calls, [])
        self.assertFalse((self.state / background.REQUESTS).exists())

    def test_paused_lets_the_lock_go(self):
        with background.paused(self.state) as idle:
            self.assertTrue(idle)
        self.assertNotIn(str(self.state), background._HELD)
        fd = os.open(self.state / background.LOCK, os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.close(fd)

    def test_only_a_round_holding_the_lock_requests_a_pass(self):
        checkout = self.state.parent.parent / "checkouts" / "w1" / "TauCeti"
        checkout.mkdir(parents=True)
        (checkout / "lean-toolchain").write_text("leanprover/lean4:v4.37.0\n")
        env = {"LAKE_CACHE_DIR": "/private", "TAUCETI_BUILD_CACHE_ROOT": "/pool", "GH_TOKEN": "secret"}
        background.request(checkout, env)
        self.assertFalse((self.state / background.REQUESTS).exists())
        self.assertTrue(background.stop(self.state))
        background.request(checkout, env)
        rows = json.loads((self.state / background.REQUESTS).read_text())
        self.assertEqual(list(rows), [str(checkout)])
        self.assertEqual(rows[str(checkout)]["toolchain"], "leanprover/lean4:v4.37.0")
        self.assertEqual(
            rows[str(checkout)]["env"], {"LAKE_CACHE_DIR": "/private", "TAUCETI_BUILD_CACHE_ROOT": "/pool"}
        )
        with patch.dict(os.environ, {"TAUCETI_BACKGROUND_RELINK": "0"}):
            self.assertIsNone(background.start(self.state))
        self.assertIsNone(background.start(self.state, env={"TAUCETI_BACKGROUND_RELINK": "0"}))  # The given one.

    def test_the_child_relinks_idle_trees_and_drops_finished_requests(self):
        root = self.state.parent.parent
        worktree, ordinary, unreleased = (root / name / "TauCeti" for name in ("a", "b", "c"))
        for checkout in (worktree, ordinary, unreleased):
            (checkout / ".lake").mkdir(parents=True)
        background.parked(worktree).mkdir()
        os.rmdir(worktree / ".lake")  # Released: only the parked tree is left.
        rows = {
            str(path): dict(requested_at=1, toolchain="leanprover/lean4:v4.37.0", env={"LAKE_CACHE_DIR": "/s"})
            for path in (worktree, unreleased)
        }
        (self.state / background.REQUESTS).write_text(json.dumps(rows))
        calls = []

        def between_rounds(checkout, lake, env, *, stop):
            calls.append((checkout, lake, env["ELAN_TOOLCHAIN"], env["LAKE_CACHE_DIR"]))
            return {}

        with (
            patch.dict(os.environ, {"TAUCETI_PERSISTENT_WORKTREES": "0"}),
            patch("tauceti_worker.canonical_store.between_rounds", between_rounds),
        ):
            self.assertEqual(background.main(str(self.state)), 0)
        # A per-round worktree still in place was never released: another worker's sweep may remove it.
        self.assertEqual(calls, [(worktree, background.parked(worktree), "leanprover/lean4:v4.37.0", "/s")])
        self.assertFalse((self.state / background.REQUESTS).exists())
        # A persistent worktree keeps its `.lake` in place; one parked before the switch still counts.
        (self.state / background.REQUESTS).write_text(json.dumps(rows))
        calls.clear()
        with patch("tauceti_worker.canonical_store.between_rounds", between_rounds):
            background.main(str(self.state))
        self.assertEqual(sorted(call[1] for call in calls), sorted([background.parked(worktree), unreleased / ".lake"]))
        # Without per-round worktrees the checkout keeps its `.lake` in place.
        (self.state / background.REQUESTS).write_text(json.dumps({str(ordinary): dict(env={})}))
        calls.clear()

        def unfinished(checkout, lake, env, *, stop):
            calls.append(lake)
            return {"incomplete": True}

        with (
            patch.dict(os.environ, {"TAUCETI_ROUND_WORKTREES": "0"}),
            patch("tauceti_worker.canonical_store.between_rounds", unfinished),
        ):
            background.main(str(self.state))
        self.assertEqual(calls, [ordinary / ".lake"])
        self.assertIn(str(ordinary), json.loads((self.state / background.REQUESTS).read_text()))  # Resumes later.

    def test_an_unfinished_pass_that_shared_files_resets_the_deferral_count(self):
        checkout, other = (self.state.parent.parent / name / "TauCeti" for name in ("a", "b"))
        (checkout / ".lake").mkdir(parents=True)
        path = self.state / background.REQUESTS
        cases = (
            ({"incomplete": True, "relinked": 1}, 0),
            ({"incomplete": True, "relinked_private": 1}, 0),
            ({"incomplete": True, "published_local": 1}, 0),
            ({"incomplete": True, "published_ci": 1}, 0),
            ({"incomplete": True, "in_place": 9, "deferred": 1}, 2),  # Shared nothing.
            ({"incomplete": True, "stopped": True, "relinked": 1}, 2),  # The next round wanted the tree.
            ({"skipped": "4 relinks already running on this host"}, 2),
        )
        for report, deferred in cases:
            with self.subTest(report):
                path.write_text(json.dumps({str(checkout): dict(env={}, requested_at=1, deferred=2)}))

                def between_rounds(*args, report=report, **kwargs):
                    # A row that appears during the pass is kept.
                    rows = json.loads(path.read_text())
                    path.write_text(json.dumps(rows | {str(other): dict(env={}, deferred=1)}))
                    return report

                with (
                    patch.dict(os.environ, {"TAUCETI_ROUND_WORKTREES": "0"}),
                    patch("tauceti_worker.canonical_store.between_rounds", between_rounds),
                ):
                    self.assertEqual(background.main(str(self.state)), 0)
                rows = json.loads(path.read_text())
                self.assertEqual(rows[str(checkout)], dict(env={}, requested_at=1, deferred=deferred))
                self.assertEqual(rows[str(other)]["deferred"], 1)

    def test_a_request_names_relative_stores_absolutely(self):
        self.assertTrue(background.stop(self.state))
        background.request(self.state / "checkout", {"TAUCETI_BUILD_CACHE_ROOT": "pool", "LAKE_CACHE_DIR": "store"})
        (row,) = json.loads((self.state / background.REQUESTS).read_text()).values()
        self.assertEqual(
            row["env"],
            {"TAUCETI_BUILD_CACHE_ROOT": os.path.abspath("pool"), "LAKE_CACHE_DIR": os.path.abspath("store")},
        )

    def test_the_child_checks_the_floor_of_each_pool_it_published_into_after_the_lock(self):
        checkout = self.state.parent.parent / "a" / "TauCeti"
        (checkout / ".lake").mkdir(parents=True)
        rows = {str(checkout): dict(env={"LAKE_CACHE_DIR": "/s", "TAUCETI_BUILD_CACHE_ROOT": "/pool"})}
        (self.state / background.REQUESTS).write_text(json.dumps(rows))
        held = []

        def keep_floor(pool, *, stop):
            fd = os.open(self.state / background.LOCK, os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the next round need not wait
                held.append(pool)
            finally:
                os.close(fd)
            self.assertFalse(stop())

        with (
            patch.dict(os.environ, {"TAUCETI_ROUND_WORKTREES": "0"}),
            patch("tauceti_worker.canonical_store.between_rounds", return_value={}),
            patch("tauceti_worker.cache_storage.keep_floor", keep_floor),
        ):
            self.assertEqual(background.main(str(self.state)), 0)
        self.assertEqual(held, [Path("/pool")])

    def test_the_child_leaves_a_tree_a_round_holds(self):
        self.assertTrue(background.stop(self.state))
        (self.state / background.REQUESTS).write_text(json.dumps({"/nowhere": {}}))
        result = subprocess.run(
            [sys.executable, "-m", "tauceti_worker", background.COMMAND, "--state-dir", str(self.state)],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.state / background.REQUESTS).exists())  # Untouched while a round holds the lock.

    def test_the_loop_starts_one_child_and_stops_it_on_exit(self):
        (self.state / background.REQUESTS).write_text("{}")
        started = []

        class Child:
            def __init__(self, argv, **kwargs):
                started.append(argv)
                # The loop's child stays in its session and on its output.
                assert not kwargs.get("start_new_session") and kwargs.get("cwd") is None
                assert kwargs.get("stdout") is kwargs.get("stderr") is None
                self.signals = []
                self.alive = True

            def poll(self):
                return None if self.alive else 0

            def send_signal(self, sig):
                self.signals.append(sig)
                self.alive = False

            def wait(self, timeout=None):
                return 0

        with patch.object(background.subprocess, "Popen", Child):
            child = background.start(self.state)
            self.assertIs(background.start(self.state, child), child)  # Still running: no second one.
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0][-3:], [background.COMMAND, "--state-dir", str(self.state)])
        background.finish(child)
        self.assertEqual(child.signals, [background.signal.SIGTERM])
        (self.state / background.REQUESTS).unlink()
        self.assertIsNone(background.start(self.state))  # Nothing requested.


if __name__ == "__main__":
    unittest.main()
