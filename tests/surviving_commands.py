#!/usr/bin/env python3
"""A managed macOS worker does not start a new loop while a command from its previous loop still runs.

A command that leaves the loop's process group (setsid, a daemonising tool) survives the loop. Each
case below starts one such command, which writes a file once the test releases it, and then ends the
loop the way the manager would: the loop exits and is retried, the worker is disabled and enabled
again, the manager is stopped with its workers and started again, and the worker is restarted. The
worker must wait, saying so, and start its next loop only after the earlier command has finished.
"""

from __future__ import annotations

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

root = Path(tempfile.mkdtemp(prefix="tauceti-survivors-"))
for key in ("TAUCETI_CONFIG_HOME", "TAUCETI_WORKERS_CONFIG", "TAUCETI_WORKERS_STATE_DIR", "TAUCETI_RUNTIME_DIR"):
    os.environ.pop(key, None)
os.environ["XDG_CONFIG_HOME"] = str(root / "config")
os.environ["XDG_STATE_HOME"] = str(root / "state")
os.environ["TAUCETI_RUNTIME_DIR"] = str(root / "run")

# The worker loop. On its first run it starts a command in a new session that touches
# <worker>.written once the test creates <worker>.release (or after a minute, so nothing is left
# behind). The worker named retry then exits, so the manager retries it; every other run waits on the
# wrapper's pipe like a real loop. Each run records whether the earlier command had finished.
COMMAND = r"""
import sys, time
from pathlib import Path

release, written = Path(sys.argv[1]), Path(sys.argv[2])
deadline = time.monotonic() + 60
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.05)
written.touch()
"""
LOOP = r"""
import os, subprocess, sys, time
from pathlib import Path

root = Path(sys.argv[1])
wid = Path(os.environ["TAUCETI_RUNTIME_STATUS"]).stem
written = root / f"{wid}.written"
with open(root / f"{wid}.events", "a") as events:
    events.write(f"start {int(written.exists())}\n")
spawned = root / f"{wid}.spawned"
if not spawned.exists():
    spawned.touch()
    subprocess.Popen(
        [sys.executable, str(root / "command.py"), str(root / f"{wid}.release"), str(written)],
        start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    if wid == "retry":
        time.sleep(1.5)
        sys.exit(0)
os.read(int(os.environ["TAUCETI_PARENT_PIPE_FD"]), 1)
"""
(root / "command.py").write_text(COMMAND)
(root / "loop.py").write_text(LOOP)
os.environ["TAUCETI_MANAGER_TEST_COMMAND"] = shlex.join([sys.executable, str(root / "loop.py"), str(root)])

import tauceti_worker.worker_manager as wm
from tauceti_worker import surviving_commands


def wait_for(predicate, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("condition did not become true")


def events(wid):
    path = root / f"{wid}.events"
    return path.read_text().split() if path.exists() else []


if sys.platform != "darwin":
    # Linux keeps its own containment (worker scopes, the round launcher's subreaper); nothing is tracked.
    assert surviving_commands.Survivors.create(root / "unused.commands") is None
    shutil.rmtree(root, ignore_errors=True)
    print("surviving commands: OK (not macOS: tracking disabled)")
    raise SystemExit(0)

# Saved identities: only the same live process is followed again; a reused or stale PID, or a
# malformed record, is not.
saved = root / "saved.commands"
helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
try:
    import psutil

    birth = psutil.Process(helper.pid).create_time()
    wm.atomic_json(saved, {"commands": [[helper.pid, birth]]})
    restored = surviving_commands.Survivors(saved)
    restored.restore()
    assert restored.pids() == [helper.pid]
    for records in ([[helper.pid, birth + 1]], [[1, 0], None, "x", [helper.pid]], "x"):
        wm.atomic_json(saved, {"commands": records})
        stale = surviving_commands.Survivors(saved)
        stale.restore()
        assert not stale.pids(), records
    saved.write_text("not json")
    stale = surviving_commands.Survivors(saved)
    stale.restore()
    assert not stale.pids()
finally:
    helper.kill()
    helper.wait()

# A command started in a new session by a process that then exits is still followed.
tracker = surviving_commands.Survivors(root / "tracker.commands")
script = """
import subprocess, sys, time
command = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
print(command.pid, flush=True)
sys.stdin.readline()
"""
with subprocess.Popen(
    [sys.executable, "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
) as spawner:
    command_pid = int(spawner.stdout.readline())
    assert tracker.sample()
    assert {spawner.pid, command_pid} <= set(tracker.pids())
    spawner.stdin.close()
    spawner.wait(5)
    assert tracker.sample() and tracker.pids() == [command_pid]
    assert (root / "tracker.commands").exists()
    os.kill(command_pid, 9)
    wait_for(lambda: not tracker.sample(), timeout=10)
    assert not (root / "tracker.commands").exists()

config = wm.default_workers_config()
assert config.is_relative_to(root), config
manager = None


def start_manager():
    return subprocess.Popen(
        [sys.executable, "-m", "tauceti_worker", "workers", "--config", str(config), "manager", "--interval", "0.05"],
        cwd=REPO,
        env=os.environ.copy(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def run_case(wid, interrupt):
    """Start worker `wid`, end its first loop with `interrupt`, and check the next loop's start."""
    global manager
    wm.save_worker_specs(config, [wm.WorkerSpec(id=wid)])
    if manager is None:
        manager = start_manager()
    wait_for(lambda: wm.manager_request("ping"))
    wm.manager_request("apply")
    wait_for(lambda: events(wid) == ["start", "0"])
    time.sleep(1)  # Let the wrapper sample the command before the loop ends.
    interrupt(wid)
    # The slot stays held, and says why, until the command exits. Without the wait the next loop
    # starts at once, so either outcome ends this wait.
    waiting = wait_for(
        lambda: len(events(wid)) > 2 or ((row := wm.runner_status(wid)).get("state") == "waiting-resource" and row)
    )
    assert events(wid) == ["start", "0"], (wid, "a new loop started while the command ran", events(wid))
    assert waiting.get("alive") and "earlier loop" in (waiting.get("detail") or ""), waiting
    time.sleep(1)
    assert events(wid) == ["start", "0"], (wid, events(wid))
    (root / f"{wid}.release").touch()
    wait_for(lambda: len(events(wid)) >= 4)
    assert events(wid) == ["start", "0", "start", "1"], (wid, events(wid))


def disable_then_enable(wid):
    wm.set_worker_enabled(config, wid, False)
    wait_for(lambda: not wm.runner_status(wid).get("alive"))
    wm.set_worker_enabled(config, wid, True)


def stop_manager_then_start(wid):
    global manager
    assert wm.manager_request("shutdown", stop_workers=True)
    manager.wait(30)
    wait_for(lambda: not wm.runner_status(wid).get("alive"))
    manager = start_manager()


def restart(wid):
    assert wm.manager_request("restart", id=wid)


try:
    run_case("retry", lambda wid: None)  # The loop exits by itself; restart = "always" retries it.
    run_case("disable", disable_then_enable)
    run_case("pause", stop_manager_then_start)
    run_case("restart", restart)
    print("surviving commands: OK")
finally:
    if manager is not None and manager.poll() is None:
        wm.manager_request("shutdown", stop_workers=True)
        try:
            manager.wait(30)
        except subprocess.TimeoutExpired:
            manager.terminate()
            manager.wait(5)
    shutil.rmtree(root, ignore_errors=True)
