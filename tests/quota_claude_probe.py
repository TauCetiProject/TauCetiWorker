#!/usr/bin/env python3
"""While the usage endpoint is rate-limited and no usable reading exists, one minimal model call supplies
a fresh reading through the agent's own rate_limit_event, instead of idling until Retry-After.

A 429 from `api/oauth/usage` refuses telemetry, not work; recovery used to wait on that same endpoint.
Dependency-free; no network: the "claude" executable here is a script that prints stream-json events.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import fcntl
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from tauceti_worker import constants, loop, quota

fails = 0


def check(name, got, want):
    global fails
    ok = got == want
    print(f"[{'OK ' if ok else 'XX '}] {name}: got={got!r} want={want!r}")
    fails += not ok


COOLING = quota.Provider(
    "claude",
    False,
    None,
    error="claude usage HTTP 429 (usage endpoint rate-limited; cooling down)",
    retry_after=3600,
    rate_limited=True,
    telemetry_unavailable=True,
)

# Which verdicts a probe may answer.
exhausted = quota.Window("session", 100, 50, time.time() + 3600, "exhausted")
check("a 429 with no reading is probed", quota.claude_probe_due(COOLING), True)
check("nothing to probe without a verdict", quota.claude_probe_due(None), False)
check("a known exhaustion is not probed", quota.claude_probe_due(quota.replace(COOLING, windows=[exhausted])), False)
check("a model refusal is not probed", quota.claude_probe_due(quota.replace(COOLING, model_refusal=True)), False)
rejected = quota.Provider("claude", False, None, error="claude usage HTTP 401 (credential rejected)")
check("a rejected credential is not probed", quota.claude_probe_due(rejected), False)
check("a usable reading is not probed", quota.claude_probe_due(quota.replace(COOLING, available=True)), False)
check("codex is not probed", quota.claude_probe_due(quota.replace(COOLING, name="codex")), False)
check(
    "another transient failure is not probed",
    quota.claude_probe_due(quota.replace(COOLING, rate_limited=False)),
    False,
)

FAKE = """
import json, os, sys, time
from pathlib import Path
log = Path(os.environ["FAKE_CLAUDE_LOG"])
log.write_text((log.read_text() if log.exists() else "") + json.dumps(sys.argv[1:]) + "\\n")
mode = os.environ.get("FAKE_CLAUDE_MODE", "ok")
if mode == "hang":
    time.sleep(60)
now = time.time()
windows = {
    "five_hour": {"utilization": 0.02, "resetsAt": int(now + 3 * 3600)},
    "seven_day": {"utilization": 0.05, "resetsAt": int(now + 3 * 86400)},
}
info = {"status": "allowed", "unifiedWindows": windows} if mode == "ok" else {"status": "allowed"}
print(json.dumps({"type": "rate_limit_event", "rate_limit_info": info, "session_id": "s"}), flush=True)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "OK"}), flush=True)
"""


class Worker:
    """A worker home with a Claude credential, a fake `claude`, and a 429 cooldown on its account."""

    def __init__(self, root: Path):
        self.root = root
        (root / ".claude").mkdir()
        (root / ".claude/.credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": "token"}}))
        (root / "fake_claude.py").write_text(FAKE)
        self.log = root / "calls.log"
        self.cfg = SimpleNamespace(
            home=root, wid="w", state=root / "state/w", quota_cache=root / "state/w/cache", logdir=root / "logs"
        )
        self.patches = [
            patch.dict(
                os.environ,
                {"CLAUDE_CONFIG_DIR": str(root / ".claude"), "FAKE_CLAUDE_LOG": str(self.log)},
            ),
            patch.object(constants, "CLAUDE_CMD", f"{sys.executable} {root / 'fake_claude.py'}"),
            patch.object(quota.Quota, "_claude_creds_source", lambda _self: root / ".claude"),
        ]

    def __enter__(self):
        for p in self.patches:
            p.start()
        os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        os.environ.pop("TAUCETI_CLAUDE_BILLING", None)
        self.q = quota.Quota(self.cfg)
        self.fp = quota.Quota._fingerprint("token")
        self.account = self.q._claude_account_key()
        self.q._start_cooldown("claude", self.account, 429, 3600.0, self.fp)
        return self

    def __exit__(self, *exc):
        for p in reversed(self.patches):
            p.stop()

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def verdict(self):
        with patch.object(quota, "_http_get_json", side_effect=AssertionError("usage endpoint asked")):
            return quota.Quota(self.cfg)._claude_pass(self.fp, "token", refresh=True, account=self.account)[0]


with tempfile.TemporaryDirectory() as directory, Worker(Path(directory)) as w:
    before = w.verdict()
    check("the cooldown leaves no reading", quota.claude_probe_due(before), True)
    check("the probe stores a fresh reading", w.q.probe_claude_usage(), True)
    argv = json.loads(w.calls()[0])
    check("it is one minimal turn", (argv[0], argv[argv.index("--max-turns") + 1]), ("-p", "1"))
    check("on the cheapest model", argv[argv.index("--model") + 1], quota.CLAUDE_PROBE_MODEL)
    check("with no permission bypass", "--dangerously-skip-permissions" in argv, False)
    entry = json.loads(w.q._raw_path("claude", w.fp).read_text())
    check(
        "the reading is a stream reading for the paced token", (entry["fp"], entry["source"]), (w.fp, "claude-stream")
    )
    after = w.verdict()
    check("pacing decides on it without the usage endpoint", after.available, True)
    check("the endpoint's cooldown still holds", w.q._cooldown("claude", w.account, w.fp)[0] > 3500, True)
    check("a second probe inside the interval is skipped", w.q.probe_claude_usage(), False)
    check("so the fake ran once", len(w.calls()), 1)
    marker = next(w.q._usage_dir("claude").glob("probe-claude-*.json"))
    marker.write_text(json.dumps({"at": time.time() - quota.CLAUDE_PROBE_INTERVAL_S - 1}))
    check("after the interval it may probe again", w.q.probe_claude_usage(), True)
    check("and the fake ran again", len(w.calls()), 2)

with tempfile.TemporaryDirectory() as directory, Worker(Path(directory)) as w:
    lock = os.open(w.q._usage_dir("claude") / f"fetch-{w.q._fingerprint(w.account)}.lock", os.O_CREAT | os.O_WRONLY)
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        check("a busy fetcher lock skips the probe", w.q.probe_claude_usage(), False)
    finally:
        os.close(lock)
    check("without running it", w.calls(), [])
    check(
        "an agent on an environment token is not probed",
        w.q.probe_claude_usage({**os.environ, "CLAUDE_CODE_OAUTH_TOKEN": "other-account"}),
        False,
    )
    check(
        "API billing has no windows to probe",
        w.q.probe_claude_usage({**os.environ, "TAUCETI_CLAUDE_BILLING": "api"}),
        False,
    )
    check("neither ran it", w.calls(), [])

with tempfile.TemporaryDirectory() as directory, Worker(Path(directory)) as w:
    with patch.dict(os.environ, {"FAKE_CLAUDE_MODE": "no-windows"}):
        check("an event without windows stores nothing", w.q.probe_claude_usage(), False)
    check("so the worker keeps waiting", quota.claude_probe_due(w.verdict()), True)

with tempfile.TemporaryDirectory() as directory, Worker(Path(directory)) as w:
    started = time.monotonic()
    with patch.dict(os.environ, {"FAKE_CLAUDE_MODE": "hang"}), patch.object(quota, "CLAUDE_PROBE_TIMEOUT_S", 1):
        stored = w.q.probe_claude_usage()
    check("a call that hangs is stopped and reports nothing", (stored, time.monotonic() - started < 30), (False, True))


# The loop probes before parking on such a verdict, and rechecks at once when it stored a reading.
def run_loop(verdicts, probe_result):
    sleeps, rounds, probes = [], [], []

    def chosen(*_a, **_k):
        return verdicts.pop(0)

    def round_(*_a, **_k):
        rounds.append("round")
        raise KeyboardInterrupt

    def wait(*_a, **_k):
        sleeps.append("wait")
        raise KeyboardInterrupt

    def probe(_self, env=None):
        probes.append("probe")
        return probe_result

    with (
        patch.object(loop, "choose_model", side_effect=chosen),
        patch.object(loop, "github_budget", return_value={}),
        patch.object(loop, "run_round_subprocess", side_effect=round_),
        patch.object(loop, "report_runtime"),
        patch.object(loop, "_wait_for_quota", side_effect=wait),
        patch.object(quota.Quota, "probe_claude_usage", probe),
        patch.object(loop.time, "sleep", side_effect=wait),
    ):
        args = SimpleNamespace(ignore_quota=False, bubble=False, quota_cmd=None)
        try:
            loop.cmd_loop(
                args, SimpleNamespace(wid="w", quota_cache=Path(tempfile.mkdtemp())), only=["fix"], agent="claude"
            )
        except (KeyboardInterrupt, SystemExit):
            pass
    return probes, rounds, sleeps


usable = quota.replace(COOLING, available=True, model="opus", rate_limited=False, telemetry_unavailable=False)
got = run_loop([(None, {"claude": COOLING}), ("claude", {"claude": usable})], True)
check("a stored probe reading starts the round without waiting", got, (["probe"], ["round"], []))
got = run_loop([(None, {"claude": COOLING})], False)
check("a probe that stores nothing leaves the ordinary wait", got, (["probe"], [], ["wait"]))
got = run_loop([(None, {"claude": quota.replace(COOLING, windows=[exhausted])})], True)
check("a known exhaustion waits without probing", got, ([], [], ["wait"]))
with patch.object(loop, "Quota", side_effect=RuntimeError("no config")):
    check("a probe that cannot even start leaves the ordinary wait", loop._probe_claude(SimpleNamespace()), False)

print(f"\n{'PASS' if not fails else f'FAIL ({fails})'}")
sys.exit(1 if fails else 0)
