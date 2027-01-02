#!/usr/bin/env python3
"""A provider outage must not spend a PR's fix budget.

TauCetiProject/TauCeti#1434 was retired as "fix attempts are spent (3/3) — needs a human" after three
consecutive fix rounds died to `API Error: 529 Overloaded`. The agent never attempted the fix once, so
all three attempts were charged for a failure that had nothing to do with that PR. Rounds 55, 56 and 58
of one day's log, one PR, permanently flagged for a human because the provider was busy.

Two halves are checked here: the classifier only calls a failure transient when it really is one (a
dead credential must stay charged and stay loud), and the refund hands the counters back and pauses the
round rather than letting the loop march on. Exit 0 = every case agrees; 1 = a mismatch.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import tauceti_worker as tc

agents = tc.agents
wu = tc.work_units
NoProgress = tc.config.NoProgress
fails = 0


def check(name, got, want):
    global fails
    ok = got == want
    fails += not ok
    print(f"[{'OK ' if ok else 'XX '}] {name}: got {got!r} want {want!r}")


# --- classification -------------------------------------------------------------------------------
# The 529 wording is Jeremy Kahn's report; the 401 wording is observed verbatim in a real agent log
# (logs/roadmap/agent-claude-20260620-091645.log), where that single line was the entire file.
cases = [
    ("529 overloaded", "API Error: 529 Overloaded", "provider returned 529"),
    ("503 unavailable", "API Error: 503 Service Unavailable", "provider returned 503"),
    ("429 rate limit", "API Error: 429 Too Many Requests", "provider returned 429"),
    (
        "Claude session limit",
        "You've hit your session limit · resets 9:30pm (UTC)",
        "provider subscription limit reached",
    ),
    ("Claude weekly limit", "You've hit your weekly limit", "provider subscription limit reached"),
    ("Codex usage limit", "You've hit your usage limit. Try again later.", "provider subscription limit reached"),
    ("Claude usage limit", "Claude AI usage limit reached", "provider subscription limit reached"),
    (
        "limit followed by help",
        "You've hit your usage limit\nRun /upgrade for more",
        "provider subscription limit reached",
    ),
    ("quoted usage limit", "The test asserts: You've hit your usage limit", None),
    ("500 server error", "API Error: 500 Internal Server Error", "provider returned 500"),
    ("401 stays charged", "Failed to authenticate. API Error: 401 Invalid authentication credentials", None),
    ("403 stays charged", "API Error: 403 Forbidden", None),
    ("400 stays charged", "API Error: 400 Bad Request", None),
    (
        "credit refusal",
        "Credit balance is too low\nAPI Error: 400",
        "provider credit balance exhausted",
    ),
    ("quoted credit refusal", "The test asserts: Credit balance is too low\nAPI Error: 400", None),
    ("credit text without provider status", "Credit balance is too low", None),
    ("credit text followed by auth failure", "Credit balance is too low\nAPI Error: 400\nAPI Error: 401", None),
    ("404 stays charged", "API Error: 404 model not found", None),
    ("transport reset", "Error: read ECONNRESET", "could not reach the provider"),
    ("socket hang up", "request failed: socket hang up", "could not reach the provider"),
    ("ordinary failure", "error: build failed, 3 errors in Foo.lean", None),
    ("empty log", "", None),
    # A parsed non-transient status wins over any transport word later in the same tail: a 401 that
    # happens to mention a socket is still a 401.
    ("401 beats transport", "API Error: 401 Invalid credentials\nsocket hang up", None),
    ("short preamble still counts", "warming up\nAPI Error: 529 Overloaded", "provider returned 529"),
    # The LAST status is the outcome. Taking the first would refund a run that saw a 529, retried past
    # it, and then died of a dead credential, and would charge the reverse.
    ("last status wins, transient", "API Error: 401 stale\nAPI Error: 529 Overloaded", "provider returned 529"),
    ("last status wins, terminal", "API Error: 529 Overloaded\nAPI Error: 401 Invalid", None),
    # A refund asserts the agent never ran. A transcript means it did, so a quoted status inside real
    # work is a task failure: a recovered network flake, a test asserting on an error string, the
    # agent reading a log. These are the false positives that would let a stuck PR retry for ever.
    (
        "agent worked, then failed",
        "\n".join(
            [
                "fetching mathlib cache",
                "warning: transient failure: API Error: 503, retrying",
                "cache ok",
                "building TauCeti.Analysis",
                "error: TauCeti/Foo.lean:12:0: unknown identifier",
                "build failed with 1 error",
                "agent: giving up",
            ]
        ),
        None,
    ),
    (
        "test output quoting a status",
        "\n".join(
            [
                "running tests",
                "FAIL test_retry: expected 'API Error: 529 Overloaded'",
                "AssertionError",
                "1 failed",
                "5 passed",
                "6 tests run",
                "exit 1",
            ]
        ),
        None,
    ),
    ("colon is required", "API Error529 Overloaded", None),
]
for name, text, want in cases:
    check(f"classify {name}", agents.classify_agent_failure(text), want)

check("bare number is not a status", agents.classify_agent_failure("exit 529"), None)


# --- refund ---------------------------------------------------------------------------------------
def fresh(state):
    """A Worker stub with just the pieces _refund_infra_failure touches."""
    return SimpleNamespace(counters=wu.Counters(SimpleNamespace(state=Path(state))))


CAND = SimpleNamespace(pr=1434, head="a" * 40)
KEYS = ("fix-1434-aaaaaaaaaaaa",)

with tempfile.TemporaryDirectory() as state:
    w = fresh(state)
    w.counters.write(KEYS[0], 1)

    # An agent-side failure is charged exactly as before: no refund, no pause.
    agents._LAST_AGENT_FAILURE = None
    wu._refund_infra_failure(w, CAND, "fix", KEYS)
    check("agent failure stays charged", w.counters.read(KEYS[0]), 1)

    # A provider outage hands the attempt back and pauses the round.
    agents._LAST_AGENT_FAILURE = "provider returned 529"
    raised = None
    try:
        wu._refund_infra_failure(w, CAND, "fix", KEYS)
    except NoProgress as e:
        raised = str(e)
    check("529 refunds the attempt", w.counters.read(KEYS[0]), 0)
    check("529 pauses the round", bool(raised and "not charged" in raised), True)

    # One observed failure grants exactly one refund. Without the read-and-clear accessor a second
    # caller could spend the same failure again, which is how the earlier version double-counted.
    w.counters.write(KEYS[0], 1)
    wu._refund_infra_failure(w, CAND, "fix", KEYS)
    check("one failure, one refund", w.counters.read(KEYS[0]), 1)

    # The refund never drives a counter negative (a stale counter file must not become a credit).
    w.counters.write(KEYS[0], 0)
    agents._LAST_AGENT_FAILURE = "provider returned 529"
    floored = False
    try:
        wu._refund_infra_failure(w, CAND, "fix", KEYS)
    except NoProgress:
        floored = True
    check("refund floors at zero", w.counters.read(KEYS[0]), 0)
    check("still pauses", floored, True)

# The cap stops a misclassified persistent failure from retrying for ever.
with tempfile.TemporaryDirectory() as state:
    w = fresh(state)
    agents._LAST_AGENT_FAILURE = "provider returned 529"
    charged_again = False
    for i in range(wu.MAX_INFRA_REFUNDS + 1):
        w.counters.write(KEYS[0], 3)
        agents._LAST_AGENT_FAILURE = "provider returned 529"
        # A new head each round: the cap is keyed on the PR precisely so pushing cannot reset it
        # while the per-PR lifetime counters keep being handed back.
        moved = SimpleNamespace(pr=CAND.pr, head=f"{i:040x}")
        try:
            wu._refund_infra_failure(w, moved, "fix", KEYS)
        except NoProgress:
            continue
        charged_again = True  # returned without raising ⇒ the cap fired
    check("cap survives a moving head", charged_again, True)
    check("cap leaves the attempt charged", w.counters.read(KEYS[0]), 3)

for refusal in (
    "provider credit balance exhausted",
    "provider subscription limit reached",
    "Codex refused authoring access before doing work",
):
    with tempfile.TemporaryDirectory() as state:
        w = fresh(state)
        for _ in range(wu.MAX_INFRA_REFUNDS + 3):
            w.counters.write(KEYS[0], 1)
            agents._LAST_AGENT_FAILURE = refusal
            try:
                wu._refund_infra_failure(w, CAND, "fix", KEYS)
            except NoProgress:
                pass
            else:
                check(f"{refusal} always stops the round", False, True)
        check(f"{refusal} cannot exhaust a PR's allowance", w.counters.read(KEYS[0]), 0)
        check(f"{refusal} leaves the ambiguous-refund allowance intact", w.counters.read(f"infra-fix-{CAND.pr}"), 0)
        w.counters.write(KEYS[0], 1)
        agents._LAST_AGENT_FAILURE = "provider returned 529"
        try:
            wu._refund_infra_failure(w, CAND, "fix", KEYS)
        except NoProgress:
            pass
        check("a later genuine 529 still gets its refund", w.counters.read(KEYS[0]), 0)

# Exercise the CLI's actual 401 text through the renderer, process wrapper and on-disk counters.
with tempfile.TemporaryDirectory() as state:
    w = fresh(state)
    failure = {
        "type": "turn.failed",
        "error": {"message": "unexpected status 401 Unauthorized: expired access token"},
    }
    work_event = {"type": "item.completed", "item": {"id": "m", "type": "agent_message", "text": "working"}}
    for completed_work in (False, False, False, True):
        events = [work_event, failure] if completed_work else [failure]
        jsonl = "\n".join(map(json.dumps, events))
        w.counters.incr(KEYS[0])
        rc = agents.run_agent_proc(
            [sys.executable, "-c", f"print({jsonl!r}); raise SystemExit(1)"],
            env=dict(os.environ),
            logdir=Path(state) / "logs",
            label="agent-codex",
            provider="codex",
        )
        check("Codex 401 exits unsuccessfully", rc, 1)
        check("Codex JSONL preserves the evidence of work", agents.take_last_agent_run()["saw_work"], completed_work)
        try:
            wu._refund_infra_failure(w, CAND, "fix", KEYS)
        except NoProgress as error:
            paused = agents.CODEX_AUTHORING_ACCESS_REFUSED in str(error)
        else:
            paused = False
        check("Codex 401 pauses only a zero-work turn", paused, not completed_work)
        check("Codex 401 persisted fix attempts", fresh(state).counters.read(KEYS[0]), int(completed_work))

# Codex 0.169.1 reports these when it cannot renew a ChatGPT login.
for message in (
    "Your access token could not be refreshed because your refresh token has expired. Please log out and sign in again.",
    "Your access token could not be refreshed because your refresh token was already used. Please log out and sign in again.",
    "Your access token could not be refreshed because your refresh token was revoked. Please log out and sign in again.",
    "Your access token could not be refreshed. Please log out and sign in again.",
    "Your access token could not be refreshed because you have since logged out or signed in to another account. Please sign in again.",
):
    with tempfile.TemporaryDirectory() as state:
        w = fresh(state)
        home = Path(state) / "home"
        (home / ".codex").mkdir(parents=True)
        auth = home / ".codex" / "auth.json"
        auth.write_text(json.dumps({"tokens": {"account_id": "acct-test", "access_token": "initial"}}))
        cfg = SimpleNamespace(home=home, quota_cache=Path(state) / "cache")
        profile = agents.resolve_authoring_profile("codex", cli_model="gpt-6.2-sol")
        events = [
            {"type": "error", "message": message},
            {"type": "turn.failed", "error": {"message": message}},
        ]
        jsonl = "\n".join(map(json.dumps, events))
        env = dict(os.environ, CODEX_HOME=str(home / ".codex"))
        w.counters.incr(KEYS[0])
        from unittest.mock import patch

        with patch.dict(os.environ, {"CODEX_HOME": str(home / ".codex")}):
            rc = agents.run_agent_proc(
                [sys.executable, "-c", f"print({jsonl!r}); raise SystemExit(1)"],
                env=env,
                logdir=Path(state) / "logs",
                label="agent-codex",
                provider="codex",
                quota_cfg=cfg,
            )
        check("Codex refresh failure exits unsuccessfully", rc, 1)
        with patch.dict(os.environ, {"CODEX_HOME": str(home / ".codex")}):
            agents.note_codex_round_rejection(cfg, profile, profile, agents.take_last_agent_run())
        try:
            wu._refund_infra_failure(w, CAND, "fix", KEYS)
        except NoProgress as error:
            paused = agents.CODEX_AUTHORING_ACCESS_REFUSED in str(error)
        else:
            paused = False
        check("Codex refresh failure pauses the round", paused, True)
        check("Codex refresh failure refunds the saved counter", fresh(state).counters.read(KEYS[0]), 0)
        with patch.dict(os.environ, {"CODEX_HOME": str(home / ".codex")}):
            try:
                agents.validate_codex_authoring_access(cfg, profile)
            except NoProgress:
                paused = True
            else:
                paused = False
            check("the same credential remains paused", paused, True)
            auth.write_text(json.dumps({"tokens": {"account_id": "acct-test", "access_token": "renewed"}}))
            try:
                agents.validate_codex_authoring_access(cfg, profile)
            except NoProgress:
                paused = True
            else:
                paused = False
            check("a new credential for the same account ends the pause", paused, False)

# --- rounds with no PR ----------------------------------------------------------------------------
# A roadmap round has no attempt counter, but an agent that never ran still did nothing rather than
# failed: on 30 Nov 2026 every roadmap round on tauchonki was recorded as `failed` on the credit refusal.
for refusal in ("provider credit balance exhausted", "provider returned 529"):
    agents._LAST_AGENT_FAILURE = refusal
    raised = None
    try:
        wu._agent_never_ran("roadmap", 1)
    except NoProgress as e:
        raised = str(e)
    check(f"roadmap {refusal} is no-progress", bool(raised and refusal in raised), True)
    check(f"roadmap {refusal} is consumed", agents._LAST_AGENT_FAILURE, None)

# A local admission wait is not reclassified: it keeps its typed wait, as check_result would raise.
ctx = SimpleNamespace(blocked_reason="waiting for budget funding", wait_state="waiting-budget", launched=False)
saved, tc.claude_api.CURRENT_CONTEXT = tc.claude_api.CURRENT_CONTEXT, ctx
agents._LAST_AGENT_FAILURE = "local API admission unavailable: waiting for budget funding"
try:
    wu._agent_never_ran("roadmap", 75)
    kind = None
except Exception as e:  # noqa: BLE001 - the test inspects the type
    kind = type(e).__name__
finally:
    tc.claude_api.CURRENT_CONTEXT = saved
check("roadmap admission wait stays a typed wait", kind, "AdmissionUnavailable")

agents._LAST_AGENT_FAILURE = None
check("roadmap agent failure stays a failure", wu._agent_never_ran("roadmap", 1), 1)
agents._LAST_AGENT_FAILURE = "provider credit balance exhausted"
check("roadmap success is untouched", wu._agent_never_ran("roadmap", 0), 0)
check("roadmap success leaves the record", agents._LAST_AGENT_FAILURE, "provider credit balance exhausted")

agents._LAST_AGENT_FAILURE = None
print("\nFAIL" if fails else "\nall infra-failure budget checks passed")
sys.exit(1 if fails else 0)
