#!/usr/bin/env python3
"""Agent subprocess telemetry carries exact worker-round/invocation correlation."""

import _isolated_state  # noqa: F401

# isort: split
import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from tauceti_worker import activity, agents
from tauceti_worker import fleet_capacity

fails = 0


def check(name, condition):
    global fails
    ok = bool(condition)
    print(f"[{'OK ' if ok else 'XX '}] {name}")
    fails += not ok


class FakeProc:
    def __init__(self, output):
        self.pid = 12345
        self.stdin = None
        self.stdout = io.StringIO(output)
        self.returncode = 0

    def wait(self):
        return self.returncode


events = "\n".join(
    json.dumps(event)
    for event in [
        {"type": "thread.started", "thread_id": "thread-test"},
        {"type": "turn.started"},
        {
            "type": "item.started",
            "item": {"id": "cmd1", "type": "command_execution", "command": "lake build TauCeti.Test", "status": "in_progress"},
        },
        {
            "type": "item.completed",
            "item": {
                "id": "cmd1",
                "type": "command_execution",
                "command": "lake build TauCeti.Test",
                "status": "completed",
                "exit_code": 0,
                "aggregated_output": "ok",
            },
        },
        {"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 2, "output_tokens": 3}},
    ]
) + "\n"

saved_owned = agents.owned_process
saved_admission = fleet_capacity.check_launch_admission
fleet_capacity.check_launch_admission = lambda: None


@contextlib.contextmanager
def fake_owned(*_args, **_kwargs):
    yield FakeProc(events)


agents.owned_process = fake_owned
try:
    with tempfile.TemporaryDirectory() as td:
        rnd = activity.Round("worker-test")
        rnd.select("fix")
        rc = agents.run_agent_proc(
            [
                "codex",
                "exec",
                "--json",
                "--model",
                "gpt-6.2-sol",
                "-c",
                'model_reasoning_effort="high"',
                "-",
            ],
            env={"TAUCETI_WORKER_ID": "worker-test"},
            logdir=Path(td),
            label="agent-codex",
            provider="codex",
        )
        check("fake invocation exits successfully", rc == 0)
        files = list(Path(td).glob("agent-codex-2*-telemetry.json"))
        check("timestamped invocation telemetry exists", len(files) == 1)
        telemetry = json.loads(files[0].read_text()) if files else {}
        check("filename carries invocation ID", telemetry.get("invocation_id") and telemetry["invocation_id"] in files[0].name)
        check("exact worker and activity round IDs", telemetry.get("worker_id") == "worker-test" and telemetry.get("worker_activity_round_id") == rnd.id)
        check("round kind becomes component", telemetry.get("component") == "fix" and telemetry.get("round_kind") == "fix")
        check("model and effort are recorded", telemetry.get("model") == "gpt-6.2-sol" and telemetry.get("effort") == "high")
        check("launch finish duration are recorded", all(isinstance(telemetry.get(k), (int, float)) for k in ("launched_at", "finished_at", "duration_seconds")))
        check("first output latency is recorded", isinstance(telemetry.get("first_output_latency_seconds"), (int, float)))
        check("structured and work latencies are recorded", isinstance(telemetry.get("first_structured_event_latency_seconds"), (int, float)) and isinstance(telemetry.get("first_work_event_latency_seconds"), (int, float)))
        check("turn phase events are recorded", [row.get("event") for row in telemetry.get("phases", [])] == ["started", "completed"])
        tools = telemetry.get("tool_invocations") or []
        check(
            "command timing and scoped resource facts are recorded",
            len(tools) == 1
            and tools[0].get("item_id") == "cmd1"
            and tools[0].get("command_kind") == "lake"
            and tools[0].get("exit_code") == 0
            and isinstance(tools[0].get("duration_seconds"), (int, float))
            and tools[0].get("output_bytes") == 2
            and "command" not in tools[0],
        )
        check("usage remains recorded", telemetry.get("usage", {}).get("input_tokens") == 10)
        last = agents.take_last_agent_run()
        check("in-process record carries exact IDs", last and last.get("invocation_id") == telemetry.get("invocation_id") and last.get("worker_activity_round_id") == rnd.id)
        rnd.finish()
finally:
    agents.owned_process = saved_owned
    fleet_capacity.check_launch_admission = saved_admission

print(f"{'PASS' if not fails else 'FAIL'}: {fails} failure(s)")
raise SystemExit(bool(fails))
