#!/usr/bin/env python3
"""Host execution ignores old containment state and cleans only its owned groups."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tauceti_worker import agents, processes
from tauceti_worker import process_guard as guard


def running(pid):
    if sys.platform == "linux":
        try:
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
        except (FileNotFoundError, ProcessLookupError):
            return False
    result = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return bool(result.stdout.strip()) and not result.stdout.strip().startswith("Z")


def write_pid(path):
    """Child-side statements that publish the child's PID at `path` by rename.

    Tests poll for the file and then read it, so it must never exist empty: a reader
    could see it between open and write, and a TERM handled there would leave it so.
    """
    partial = f"{path}.partial"
    return f"import os; open({partial!r},'w').write(str(os.getpid())); os.replace({partial!r},{str(path)!r}); "


class Cleanup(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        markers = self.root / "activity/containment-unconfirmed"
        markers.mkdir(parents=True)
        (markers / "broken.json").write_text("{broken")
        (markers / "old.json").write_text('{"boundary": "old", "pid_namespace": 42}')
        (self.root / "quiescence.json").write_text("not json")
        self.probe = self.root / "namespace-probed"
        bwrap = self.root / "bwrap"
        bwrap.write_text(f"#!/bin/sh\ntouch '{self.probe}'\nexit 93\n")
        bwrap.chmod(0o700)
        self.env = {
            **os.environ,
            "PATH": f"{self.root}:{os.environ['PATH']}",
            "TAUCETI_ACTIVITY_DIR": str(markers.parent),
            "TAUCETI_PROCESS_CONTAINMENT": "required",
            "TAUCETI_SHARED_MATHLIB_BUILDS": "off",
        }
        self.pidfile = self.root / "tool.pid"
        self.addCleanup(self.cleanup_tool)

    def cleanup_tool(self):
        if self.pidfile.exists():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(self.pidfile.read_text()), signal.SIGKILL)

    def command(self, *, hang=False, inherit_output=False, detached=False, double_fork=False):
        # The background child remains in its parent's group and ignores TERM so
        # successful cleanup has to reach KILL. Some cases deliberately inherit pipes.
        # It sleeps far longer than any wait below, so only cleanup, never its own exit, ends it.
        code = (
            "import os,signal,sys,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); "
            + ("exec('if os.fork(): os._exit(0)'); " if double_fork else "")
            + write_pid(self.pidfile)
            + "time.sleep(3600)"
        )
        parent = (
            "import subprocess,sys,time; from pathlib import Path; "
            f"child=subprocess.Popen([sys.executable,'-c',{code!r}]"
            + ("" if inherit_output else ",stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL")
            + (",start_new_session=True" if detached else "")
            + "); "
            f"p=Path({str(self.pidfile)!r}); "
            "exec('while not p.exists(): time.sleep(.01)'); "
            "print('ready',flush=True); " + ("time.sleep(60)" if hang else "sys.exit(0)")
        )
        return [sys.executable, "-c", parent]

    def assert_cleaned(self):
        self.assertTrue(self.pidfile.exists())
        pid = int(self.pidfile.read_text())
        deadline = time.monotonic() + 30  # Two-second TERM grace plus scheduling/reaping time.
        while running(pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(running(pid))
        self.assertFalse(self.probe.exists(), "host execution probed PID namespaces")
        self.assertEqual((self.root / "quiescence.json").read_text(), "not json")
        self.assertEqual((self.root / "activity/containment-unconfirmed/broken.json").read_text(), "{broken")

    def test_tool_normal_exit_sweeps_owned_children_and_leaves_other_work_running(self):
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as unrelated:
            try:
                result = processes.run(self.command(), env=self.env, capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stdout.strip(), "ready")
                self.assert_cleaned()
                self.assertIsNone(unrelated.poll())
            finally:
                unrelated.terminate()
                unrelated.wait(timeout=5)

    def test_tool_timeout_retains_output_and_cleans_owned_children(self):
        with self.assertRaises(subprocess.TimeoutExpired) as error:
            # The timeout must outlast starting the tool and its child on a loaded runner (the tool
            # hangs for 60 s); a sub-second one can fire before the child exists.
            processes.run(self.command(hang=True), env=self.env, capture_output=True, timeout=15)
        self.assertIn(b"ready", error.exception.output)
        self.assert_cleaned()

    @unittest.skipUnless(sys.platform == "linux", "kernel child subreaping is Linux-specific")
    def test_detached_double_fork_is_reaped_on_normal_tool_exit(self):
        unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
        try:
            result = processes.run(
                self.command(detached=True, double_fork=True, inherit_output=True),
                env=self.env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assert_cleaned()
            self.assertIsNone(unrelated.poll())
        finally:
            unrelated.kill()
            unrelated.wait()

    @unittest.skipUnless(sys.platform == "linux", "kernel child subreaping is Linux-specific")
    def test_timeout_reaps_detached_child(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            processes.run(self.command(hang=True, detached=True), env=self.env, capture_output=True, timeout=15)
        self.assert_cleaned()

    @unittest.skipUnless(sys.platform == "linux", "kernel child subreaping is Linux-specific")
    def test_detached_orphans_are_reaped_while_the_tool_is_still_running(self):
        orphan = write_pid(self.pidfile)
        intermediary = (
            f"import subprocess,sys; subprocess.Popen([sys.executable,'-c',{orphan!r}], start_new_session=True)"
        )
        parent = f"import subprocess,sys,time; subprocess.run([sys.executable,'-c',{intermediary!r}]); time.sleep(60)"
        with processes.owned_process([sys.executable, "-c", parent], env=self.env) as process:
            deadline = time.monotonic() + 10
            while not self.pidfile.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(self.pidfile.exists())
            path = Path(f"/proc/{int(self.pidfile.read_text())}")
            # Its own deadline: a slow start must not eat the reaping time. The tool sleeps 60 s,
            # so reaping within this one still happens before session exit.
            deadline = time.monotonic() + 10
            while path.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(path.exists(), "orphan zombie retained until session exit")
            self.assertIsNone(process.poll())

    def test_guard_keeps_git_maintenance_in_the_tool_lifetime(self):
        result = processes.run(
            ["git", "config", "--get", "gc.autoDetach"], env=self.env, capture_output=True, text=True
        )
        self.assertEqual(result.stdout.strip(), "false")
        self.assertEqual(result.returncode, 0)

    def test_cleanup_does_not_stop_sweeping_after_a_permission_failure(self):
        with (
            patch.object(guard.Path, "read_text", return_value="101 102"),
            patch.object(guard.os, "kill", side_effect=[PermissionError(), None]) as kill,
            patch.object(guard, "reap_exited", return_value=True),
            contextlib.redirect_stderr(__import__("io").StringIO()),
        ):
            self.assertTrue(guard.reap_children(grace=0))
        self.assertEqual([call.args[0] for call in kill.call_args_list], [101, 102])

    def test_cleanup_waits_for_slow_exit_after_one_second(self):
        with (
            patch.object(guard.Path, "read_text", return_value="101"),
            patch.object(guard.os, "kill"),
            patch.object(guard, "reap_exited", side_effect=[False, True]),
            patch.object(guard.time, "monotonic", side_effect=[0, 0.1, 1.2, 1.3]),
            patch.object(guard.time, "sleep"),
        ):
            self.assertTrue(guard.reap_children(grace=0))

    def test_cancellation_gives_the_tool_time_to_flush(self):
        self.flush_on_cancel()

    def test_group_fallback_also_gives_the_tool_time_to_flush(self):
        with patch.object(
            processes,
            "PARENT_BOUND_AGENT",
            processes.PARENT_BOUND_AGENT.replace("subreaper = enable_subreaper()", "subreaper = False"),
        ):
            self.flush_on_cancel()

    def flush_on_cancel(self):
        flushed = self.root / "flushed"
        code = (
            "import signal,sys,time; from pathlib import Path; "
            f"signal.signal(signal.SIGTERM,lambda *_: (time.sleep(.15),Path({str(flushed)!r}).write_text('done'),sys.exit(0))); "
            + write_pid(self.pidfile)
            + "time.sleep(3600)"
        )
        with processes.owned_process([sys.executable, "-c", code], env=self.env) as process:
            deadline = time.monotonic() + 5
            while not self.pidfile.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(self.pidfile.exists())
            process.terminate()
            self.assertEqual(process.wait(timeout=5), -signal.SIGTERM)
        self.assertEqual(flushed.read_text(), "done")

    @unittest.skipUnless(sys.platform == "linux", "kernel child subreaping is Linux-specific")
    def test_sigkilled_owner_reaps_detached_double_fork(self):
        command = self.command(hang=True, detached=True, double_fork=True)
        code = f"from tauceti_worker.processes import run; run({command!r}, capture_output=True, timeout=60)"
        owner = subprocess.Popen([sys.executable, "-c", code], env=self.env)
        try:
            deadline = time.monotonic() + 10
            while not self.pidfile.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(self.pidfile.exists())
            owner.kill()
            owner.wait(timeout=5)
            self.assert_cleaned()
        finally:
            if owner.poll() is None:
                owner.kill()
            owner.wait(timeout=5)

    def test_tool_leader_exit_cleans_children_that_inherit_output_pipes(self):
        result = processes.run(
            self.command(inherit_output=True), env=self.env, capture_output=True, text=True, timeout=10
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("ready", result.stdout)
        self.assert_cleaned()

    def test_agent_leader_exit_cleans_children_that_inherit_output_pipes(self):
        code = (
            "from pathlib import Path; import os; from tauceti_worker.agents import run_agent_proc; "
            f"raise SystemExit(run_agent_proc({self.command(inherit_output=True)!r}, env=dict(os.environ), "
            f"cwd=Path({str(self.root)!r}), logdir=Path({str(self.root / 'logs')!r}), "
            "label='fixture', provider='test'))"
        )
        result = subprocess.run([sys.executable, "-c", code], env=self.env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_cleaned()

    def test_sigkilled_tool_owner_cleans_its_owned_group(self):
        code = (
            "from tauceti_worker.processes import run; "
            f"run({self.command(hang=True)!r}, capture_output=True, timeout=60)"
        )
        owner = subprocess.Popen(
            [sys.executable, "-c", code], env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        try:
            deadline = time.monotonic() + 10
            while not self.pidfile.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(self.pidfile.exists(), "tool never started")
            owner.kill()
            owner.wait(timeout=5)
            self.assert_cleaned()
        finally:
            if owner.poll() is None:
                owner.kill()
            owner.wait(timeout=5)

    def test_tool_preserves_an_inherited_optional_cache_lease(self):
        with (self.root / "lease").open("w+") as lease:
            environment = {**self.env, "TAUCETI_SHARED_MATHLIB_LEASE_FD": str(lease.fileno())}
            result = processes.run(
                [sys.executable, "-c", "import os; os.fstat(int(os.environ['TAUCETI_SHARED_MATHLIB_LEASE_FD']))"],
                env=environment,
                capture_output=True,
                timeout=10,
            )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_closed_optional_lease_does_not_block_tools(self):
        result = processes.run(
            [sys.executable, "-c", "import os; assert 'TAUCETI_SHARED_MATHLIB_LEASE_FD' not in os.environ"],
            env={**self.env, "TAUCETI_SHARED_MATHLIB_LEASE_FD": "99999999"},
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_host_agent_needs_no_namespace_or_history_scan(self):
        profile = agents.AuthoringProfile("claude", "fixture", None, "fixture", "fixture")
        real_glob = Path.glob

        def glob(path, pattern):
            if path == self.root / "activity/containment-unconfirmed":
                self.fail("worker startup scanned old cleanup markers")
            return real_glob(path, pattern)

        with (
            patch.dict(os.environ, self.env),
            patch.object(agents, "host_agent_argv", return_value=(self.command(), self.env)),
            patch.object(agents, "host_build_cache_context", return_value=contextlib.nullcontext([])),
            patch.object(Path, "glob", glob),
            patch("tauceti_worker.github_transport.execute", side_effect=AssertionError("unexpected GitHub read")),
        ):
            self.assertEqual(agents.run_agent_host(self.root, "fixture", profile, self.root / "logs"), 0)
        self.assert_cleaned()

    def test_claim_cancellation_cleans_owned_agent_group(self):
        event = threading.Event()

        def cancel_when_started():
            deadline = time.monotonic() + 10
            while not self.pidfile.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            event.set()

        watcher = threading.Thread(target=cancel_when_started)
        watcher.start()
        try:
            rc = agents.run_agent_proc(
                self.command(hang=True, detached=sys.platform == "linux", double_fork=sys.platform == "linux"),
                env=self.env,
                cwd=self.root,
                logdir=self.root / "logs",
                label="fixture",
                provider="test",
                cancel_event=event,
            )
        finally:
            watcher.join(timeout=10)
        self.assertNotEqual(rc, 0)
        self.assert_cleaned()


if __name__ == "__main__":
    unittest.main()
