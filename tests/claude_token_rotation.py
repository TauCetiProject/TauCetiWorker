#!/usr/bin/env python3
"""A host Claude round whose login is replaced while it runs resumes its session with the new token (#1407).

A stand-in `claude` on PATH reads the isolated credential file as the real one does, records each launch,
and answers from a script of outcomes, so the whole path runs: launch, transcript, mirror and resume."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import errno
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from tauceti_worker import agents, runtime_status, work_units

if sys.platform == "darwin":
    print("[SKIP] the Claude login is mirrored from a file on Linux only (macOS uses the Keychain)")
    sys.exit(0)

SESSION = "35beb690-6da2-4657-ad9c-e64343eb12db"

FAKE = r"""#!@PYTHON@
import json, os, sys
from pathlib import Path
root = Path(os.environ["ROTATION_TEST"])
creds = Path(os.environ["CLAUDE_CONFIG_DIR"]) / ".credentials.json"
calls = root / "calls.jsonl"
n = len(calls.read_text().splitlines()) if calls.exists() else 0
step = json.loads((root / "steps.json").read_text())[n]
args = sys.argv[1:]
with calls.open("a") as f:
    f.write(json.dumps(dict(
        token=json.loads(creds.read_text())["claudeAiOauth"]["accessToken"],
        resume=args[args.index("--resume") + 1] if "--resume" in args else None,
        prompt=args[args.index("-p") + 1], cwd=os.getcwd(), edit=Path("edit").exists())) + "\n")
def out(**event): print(json.dumps(event), flush=True)
out(type="system", subtype="init", session_id=step.get("session", "@SESSION@"))
if step.get("work", True):
    out(type="assistant", message=dict(content=[dict(type="tool_use", id="t", name="Bash", input=dict(command="true"))]))
    Path("edit").write_text("uncommitted")
if step.get("retried"):  # a 401 the agent got past
    out(type="system", subtype="api_retry", attempt=1, error_status=401, error="authentication_failed")
if step.get("rotate"):  # the operator's own Claude Code refreshes the login
    source = Path(os.environ["ROTATION_SOURCE"]) / ".credentials.json"
    source.write_text(json.dumps(dict(claudeAiOauth=dict(accessToken=step["rotate"], refreshToken="R", expiresAt=1))))
if step.get("die"):
    sys.exit(1)
status = step.get("status")
if status:
    text = step.get("text", "Failed to authenticate: OAuth token revoked. Log in again.")
    out(type="result", subtype="success", is_error=True, api_error_status=status, result=text)
    sys.exit(1)
out(type="result", subtype="success", is_error=False, result="done")
"""

fails = 0


def check(name, got, want):
    global fails
    ok = got == want
    print(f"[{'OK ' if ok else 'XX '}] {name}: {got!r}")
    if not ok:
        print(f"      expected: {want!r}")
        fails += 1


def round_(steps, *, before=None, cancelled=False, late=None, run=None, **extra):
    """Run one host round; return its exit code, the launches, its output and the runtime status.

    ``run(checkout, cfg, logs)`` replaces the direct call to the host launcher."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        source, iso, bin_, checkout = root / "real/.claude", root / "iso/.claude", root / "bin", root / "checkout"
        for d in (source, iso, bin_, checkout):
            d.mkdir(parents=True)
        login = dict(claudeAiOauth=dict(accessToken="old", expiresAt=1))
        (iso / ".credentials.json").write_text(json.dumps(login))
        login["claudeAiOauth"].update(accessToken=before or "old", refreshToken="R")
        (source / ".credentials.json").write_text(json.dumps(login))
        (iso / ".tauceti-creds-source").write_text(str(source))
        (root / "steps.json").write_text(json.dumps(steps))
        (bin_ / "claude").write_text(FAKE.replace("@PYTHON@", sys.executable).replace("@SESSION@", SESSION))
        (bin_ / "claude").chmod(0o755)
        env = {
            "PATH": f"{bin_}:{os.environ['PATH']}",
            "CLAUDE_CONFIG_DIR": str(iso),
            "ROTATION_TEST": str(root),
            "ROTATION_SOURCE": str(source),
            runtime_status.STATUS_ENV: str(root / "status.json"),
            **extra,
        }
        event = threading.Event() if cancelled else None
        saved_wait = agents._claude_login_replaced

        def replaced(*args):
            if event is not None:
                event.set()  # the lease is lost just as the agent ends
            if (
                late and login["claudeAiOauth"]["accessToken"] != late
            ):  # the new token is written only after the agent has exited
                login["claudeAiOauth"]["accessToken"] = late
                text = json.dumps(login)
                threading.Timer(1.2, (source / ".credentials.json").write_text, [text]).start()
            return saved_wait(*args)

        output = io.StringIO()
        with (
            patch.dict(os.environ, env),
            patch.object(agents, "CLAUDE_ROTATION_WAIT", 10 if late else 0),
            patch.object(agents, "_claude_login_replaced", replaced),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(output),
        ):
            for name in ("TAUCETI_STREAM", "TAUCETI_AGENT_ECHO"):
                os.environ.pop(name, None)
            if "CLAUDE_CODE_OAUTH_TOKEN" not in extra:
                os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
            cfg = types.SimpleNamespace(home=root / "iso", state=root / "state")
            if run is not None:
                rc = run(checkout, cfg, root / "logs")
            else:
                rc = agents.run_agent_host(
                    checkout,
                    "the task",
                    "claude",
                    root / "logs",
                    cancel_event=event,
                    quota_cfg=cfg,
                    cache_note=False,
                    host_caches=False,
                )
        stored = json.loads((iso / ".credentials.json").read_text())["claudeAiOauth"]
        check("the worker's copy has no refresh token", stored.get("refreshToken"), None)
        calls = [json.loads(line) for line in (root / "calls.jsonl").read_text().splitlines()]
        check("every launch ran in the round's checkout", {c["cwd"] for c in calls}, {str(checkout.resolve())})
        return rc, calls, output.getvalue(), runtime_status.read_json(root / "status.json")


revoked = {"status": 401}

rc, calls, output, status = round_([{"rotate": "new", **revoked}, {}])
check("a round whose login is replaced finishes", rc, 0)
check("it resumes the same session with the new token", [(c["token"], c["resume"]) for c in calls], [
    ("old", None),
    ("new", SESSION),
])  # fmt: skip
check("the resumed agent finds its uncommitted edit", calls[1]["edit"], True)
check("it is told to continue, not given the task again", calls[1]["prompt"], agents.CLAUDE_ROTATION_PROMPT)
check("the log says why", f"login was replaced mid-round; resuming session {SESSION}" in output, True)
check("the recovered failure is not left on the status", status.get("failure_reason"), None)

rc, calls, _, status = round_([revoked])
check("a 401 with no new token fails as before", (rc, len(calls)), (1, 1))
check("and stays on the status", "exited with status 1" in (status.get("failure_reason") or ""), True)

rc, calls, _, _ = round_([{"rotate": "new", **revoked}, revoked])
check("a new token that is refused too is not retried", (rc, len(calls)), (1, 2))

rc, calls, _, _ = round_([{"rotate": f"t{i}", **revoked} for i in range(9)])
check("resumes are bounded", (rc, len(calls)), (1, 1 + agents.CLAUDE_ROTATION_RESUMES))

rc, calls, _, _ = round_([{"rotate": "new", "status": 529}])
check("another provider failure is not resumed", (rc, len(calls)), (1, 1))

rc, calls, _, _ = round_([{"rotate": "new", "work": False, **revoked}])
check("a run that did no work is not resumed", (rc, len(calls)), (1, 1))

rc, calls, _, _ = round_([{"rotate": "new", **revoked}], cancelled=True)
check("a round that lost its lease is not resumed", (rc, len(calls)), (1, 1))

rc, calls, _, _ = round_([{"rotate": "new", **revoked}], CLAUDE_CODE_OAUTH_TOKEN="env")
check("an agent that does not use the file is not resumed", (rc, len(calls)), (1, 1))

rc, calls, _, _ = round_([{}], before="fresh")
check("a login replaced during preparation is used from the start", [c["token"] for c in calls], ["fresh"])

for name, second in {
    "an overload": {"work": False, "status": 529},
    "a usage limit": {"work": False, "status": 429, "text": "You've hit your session limit"},
}.items():
    rc, calls, _, _ = round_([{"rotate": "new", **revoked}, second])
    infra, run = agents.take_last_agent_infra_failure(), agents.take_last_agent_run()
    check(f"a resume stopped at once by {name} is not refunded", (rc, len(calls), infra), (1, 2, None))
    check("the round still counts as having worked", run["saw_work"], True)

rc, calls, _, _ = round_([{"rotate": "a", **revoked}, {"rotate": "b", "work": False, **revoked}, {}])
check("a login replaced again at the resume is followed", (rc, [c["token"] for c in calls]), (0, ["old", "a", "b"]))

rc, calls, _, _ = round_([revoked, {}], late="late")
check("a token written after the agent exits is waited for", (rc, calls[-1]["token"]), (0, "late"))

rc, calls, _, _ = round_([{"rotate": "new", "retried": True, "die": True}])
check("a 401 the agent retried past does not resume a crash", (rc, len(calls)), (1, 1))

rc, calls, _, _ = round_([{"rotate": "new", "session": "--help", **revoked}])
check("a malformed session id is never passed on", (rc, len(calls)), (1, 1))

rc, calls, _, _ = round_([{"rotate": "new", **revoked}], TAUCETI_ROUND_DEADLINE=str(time.time() + 30))
check("a round about to end is not resumed", (rc, len(calls)), (1, 1))

rc, calls, _, _ = round_([{"rotate": "new", **revoked}], TAUCETI_CLAUDE_BILLING="api")
check("an API-billed agent is not resumed", (rc, len(calls)), (1, 1))


def fix_ci_round(steps, *, unstartable):
    """A fix-ci round through do_fix_ci with its persisted counters. ``unstartable(argv)`` picks the
    launches whose process cannot be created. Return what round_ does, then both attempt counters."""
    counters = []

    def run(checkout, cfg, logs):
        git = ["git", "-C", str(checkout), "-c", "user.name=t", "-c", "user.email=t@example.org"]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "head"], check=True)
        head = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        cfg.checkout, cfg.logdir, cfg.wid = checkout, logs, "test"
        w = types.SimpleNamespace(
            cfg=cfg,
            claims=types.SimpleNamespace(begin_branch_work=lambda *a: True),
            counters=work_units.Counters(cfg),
        )
        pr = types.SimpleNamespace(number=7, head_owner="fork", head_repo="TauCeti", head_ref="branch")
        opts = types.SimpleNamespace(agent_name="Claude", work_model="claude")
        start = agents.owned_process

        def owned_process(argv, **kwargs):
            if unstartable(argv):
                raise OSError(errno.EAGAIN, "Resource temporarily unavailable")
            return start(argv, **kwargs)

        def host(*args, **kwargs):
            kwargs["cancel_event"] = None  # it asks GitHub whether the PR was paused
            return agents.run_agent_host(*args, **kwargs, cache_note=False, host_caches=False)

        try:
            with (
                patch.object(work_units, "prepare_checkout", lambda *a, **k: True),
                patch.object(work_units, "gh_run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", "")),
                patch.object(work_units, "run_agent_host", host),
                patch.object(agents, "owned_process", owned_process),
            ):
                return work_units.do_fix_ci(
                    w, types.SimpleNamespace(open_prs=[pr]), work_units.Candidate(7, head), opts, False
                )
        except agents.AgentLaunchUnavailable:
            return "never started"
        finally:
            stored = work_units.Counters(cfg)
            counters.extend(stored.read(key) for key in (f"ci-7-{head[:12]}", "ci-pr-7"))

    return *round_(steps, run=run), counters


rc, calls, _, status, counters = fix_ci_round(
    [{"rotate": "new", **revoked}], unstartable=lambda argv: "--resume" in argv
)
run = agents.take_last_agent_run()
check("a round whose resume cannot start fails and stays charged", (rc, len(calls), counters), (1, 1, [1, 1]))
check("it is not an outage to refund", agents.take_last_agent_infra_failure(), None)
check("it still counts as having worked", bool(run and run["saw_work"]), True)
check("the status says why", "could not be resumed" in (status.get("failure_reason") or ""), True)

rc, calls, _, _, counters = fix_ci_round(
    [{"rotate": "new", **revoked}, {"work": False, "status": 529}], unstartable=lambda argv: False
)
check("a resume that starts and is overloaded stays charged too", (rc, len(calls), counters), (1, 2, [1, 1]))

print("claude_token_rotation:", "FAIL" if fails else "PASS")
sys.exit(1 if fails else 0)
