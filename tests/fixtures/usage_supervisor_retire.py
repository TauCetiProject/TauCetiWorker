"""Retire a test's detached usage supervisor before its budget directory is deleted.

A real ClaudeAPIContext starts a usage supervisor in its own session, outside the test's process
tree. It keeps writing heartbeats and lifecycle files into the budget directory until it is retired
or the directory disappears, so a TemporaryDirectory cleanup that races it fails with ENOTEMPTY,
and a cleanup that fails leaves the supervisor running for good.
"""

import json
import time
from pathlib import Path

from tauceti_worker.usage_lifecycle import alive, durable


def retire_usage_supervisor(budget_dir, timeout=10):
    """Ask the supervisor serving `budget_dir`, if any, to retire, and wait until it has exited.

    The supervisor checks for retirement on each heartbeat, about once a second. Returns False when
    it is still alive after `timeout` seconds; the default matches ensure_supervisor's own wait for
    a retiring supervisor.
    """
    ready = Path(budget_dir) / "usage-supervisor.json"
    try:
        owner = json.loads(ready.read_text())["owner"]
    except FileNotFoundError:
        return True
    durable(ready.with_name("usage-supervisor-retire.json"), dict(owner=owner, at=time.time()))
    deadline = time.monotonic() + timeout
    while alive(owner) and time.monotonic() < deadline:
        time.sleep(0.02)
    return not alive(owner)
