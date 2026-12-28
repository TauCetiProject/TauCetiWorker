#!/usr/bin/env python3
"""ledger_blocking must key on the durable per-rubric `states`, not just the latest round's `runs`.

A reply/partial round re-runs only some rubrics, so `runs` can show an approve while another rubric is
still blocking in `states` (the #229 stranding bug). The fix stage's eligibility reads this, and it
must agree with CI's close (which also reads `states`). Dependency-free.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import tauceti_worker as tc


class FakeRS:
    """Just enough of ReviewState to call the real ledger_blocking with a crafted meta."""

    def __init__(self, data):
        self._data = data

    def gh_meta(self, pr):
        return tc.Meta(self._data, "fresh")


def blocking(data, head="H"):
    return tc.ReviewState.ledger_blocking(FakeRS(data), 1, head)


HEAD = "H"
cases = [
    # (name, meta, expected)
    (
        "states blocking while runs approve (the #229 bug)",
        {
            "head_sha": HEAD,
            "runs": [{"rubric": "naming", "verdict": "approve"}],
            "states": {"naming": "green", "documentation": "blocking_request"},
        },
        True,
    ),
    (
        "states all green/stale → not blocking",
        {
            "head_sha": HEAD,
            "runs": [{"rubric": "x", "verdict": "request_changes"}],
            "states": {"a": "green", "b": "stale"},
        },
        False,
    ),
    ("head mismatch → not blocking", {"head_sha": "OTHER", "states": {"a": "blocking_request"}}, False),
    (
        "no states map → fall back to runs (blocking)",
        {"head_sha": HEAD, "runs": [{"rubric": "x", "verdict": "request_changes"}]},
        True,
    ),
    (
        "no states map → fall back to runs (clean)",
        {"head_sha": HEAD, "runs": [{"rubric": "x", "verdict": "approve"}]},
        False,
    ),
]

fails = 0
for name, meta, expected in cases:
    got = blocking(meta)
    ok = got == expected
    print(f"[{'OK ' if ok else 'XX '}] {name}: got={got} want={expected}")
    fails += not ok

clean_cases = [
    (
        "init is not a completed adverse review",
        {"mode": "init", "states": {"reuse": "blocking_request", "scope": "stale"}, "runs": []},
        "",
    ),
    ("carried approvals with no new runs", {"states": {"reuse": "green"}, "runs": []}, HEAD),
    ("completed adverse verdict", {"states": {"reuse": "blocking_request"}, "runs": []}, HEAD),
    ("block defers untouched rubrics", {"states": {"scope": "blocking_block", "reuse": "absent"}}, HEAD),
    ("request defers stale approvals", {"states": {"reuse": "blocking_request", "scope": "stale"}}, HEAD),
    ("block defers stale approvals", {"states": {"scope": "blocking_block", "reuse": "stale"}}, HEAD),
    ("stale approval needs review", {"states": {"reuse": "stale"}, "runs": [{"verdict": "approve"}]}, ""),
    ("error needs review", {"states": {"reuse": "error"}}, ""),
    ("unfinished round needs review", {"states": {"reuse": "green", "scope": "absent"}}, ""),
    ("skeleton needs review", {"states": {}, "runs": []}, ""),
    ("unknown state needs review", {"states": {"reuse": "unknown"}}, ""),
    ("run-only completed verdict", {"runs": [{"verdict": "approve"}]}, HEAD),
    ("run-only error", {"runs": [{"verdict": "error"}]}, ""),
]
for name, meta, expected in clean_cases:
    got = tc.ReviewState.ledger_clean_head(FakeRS({"head_sha": HEAD, **meta}), 1)
    ok = got == expected
    print(f"[{'OK ' if ok else 'XX '}] {name}: got={got!r} want={expected!r}")
    fails += not ok


class FakeSource:
    """A worker source as ReviewState reads its repository: a GitHub name or a qualified ref."""

    def __init__(self, repo="", key=None):
        self.repo = repo
        if key is not None:
            self.repository = type("Ref", (), {"key": key})()


class SourceRS(FakeRS):
    def __init__(self, data, gh):
        super().__init__(data)
        self.gh = gh


TEN = dict.fromkeys(
    "correctness reuse scope attribution api-design generality placement naming documentation proof-quality".split(),
    "green",
)
GITHUB = FakeSource("TauCetiProject/TauCeti")
FORGEJO = FakeSource("TauCeti", key="forgejo:https://git.taucetiproject.org/taucetiproject/tauceti")
phased_cases = [
    # A scoreboard from an engine that predates quality-pass leaves a PR above the cutoff unreviewed.
    ("GitHub PR above the cutoff, no quality-pass", GITHUB, 45830, TEN, ""),
    ("GitHub PR above the cutoff, quality-pass green", GITHUB, 45830, {**TEN, "quality-pass": "green"}, HEAD),
    ("GitHub PR at the cutoff keeps its ten rows", GITHUB, 45000, TEN, HEAD),
    ("a block still defers the missing row", GITHUB, 45830, {**TEN, "scope": "blocking_block"}, HEAD),
    ("a request does not defer the missing row", GITHUB, 45830, {**TEN, "scope": "blocking_request"}, ""),
    ("Forgejo PR above its own cutoff", FORGEJO, 301, TEN, ""),
    ("Forgejo PR below its own cutoff", FORGEJO, 300, TEN, HEAD),
    ("an unphased repository", FakeSource("someone/else"), 45830, TEN, HEAD),
]
for name, gh, pr, states, expected in phased_cases:
    got = tc.ReviewState.ledger_clean_head(SourceRS({"head_sha": HEAD, "states": states}, gh), pr)
    ok = got == expected
    print(f"[{'OK ' if ok else 'XX '}] {name}: got={got!r} want={expected!r}")
    fails += not ok

run_only = {"head_sha": HEAD, "runs": [{"rubric": r, "verdict": "approve"} for r in TEN]}
got = tc.ReviewState.ledger_clean_head(SourceRS(run_only, GITHUB), 45830)
print(f"[{'OK ' if got == '' else 'XX '}] run-only board without quality-pass: got={got!r} want=''")
fails += got != ""

# ledger_approved, which resets the fix-round cap, needs an affirmative verdict from every rubric.
approved_cases = [
    ("every rubric green", FakeRS({"head_sha": HEAD, "states": {"a": "green", "b": "green"}}), 1, True),
    ("a stale rubric is no approval", FakeRS({"head_sha": HEAD, "states": {"a": "green", "b": "stale"}}), 1, False),
    ("a blocking rubric", FakeRS({"head_sha": HEAD, "states": {"a": "green", "b": "blocking_request"}}), 1, False),
    ("an unfinished round", FakeRS({"head_sha": HEAD, "states": {"a": "green", "b": "absent"}}), 1, False),
    ("green at another head", FakeRS({"head_sha": "OTHER", "states": {"a": "green"}}), 1, False),
    ("no verdicts", FakeRS({"head_sha": HEAD, "states": {}, "runs": []}), 1, False),
    ("init board", FakeRS({"head_sha": HEAD, "mode": "init", "states": {"a": "green"}}), 1, False),
    ("run-only approvals", FakeRS({"head_sha": HEAD, "runs": [{"rubric": "a", "verdict": "approve"}]}), 1, True),
    ("run-only errors", FakeRS({"head_sha": HEAD, "runs": [{"rubric": "a", "verdict": "error"}]}), 1, False),
    ("phased rubric missing", SourceRS({"head_sha": HEAD, "states": TEN}, GITHUB), 45830, False),
    (
        "phased rubric green",
        SourceRS({"head_sha": HEAD, "states": {**TEN, "quality-pass": "green"}}, GITHUB),
        45830,
        True,
    ),
]
for name, rs, pr, expected in approved_cases:
    got = tc.ReviewState.ledger_approved(rs, pr, HEAD)
    print(f"[{'OK ' if got == expected else 'XX '}] ledger_approved, {name}: got={got} want={expected}")
    fails += got != expected


class UnreadRS(FakeRS):
    def gh_meta(self, pr):
        return tc.Meta(self._data, "stale")


got = tc.ReviewState.ledger_approved(UnreadRS({"head_sha": HEAD, "states": {"a": "green"}}), 1, HEAD)
print(f"[{'OK ' if not got else 'XX '}] ledger_approved, unreadable scoreboard: got={got} want=False")
fails += got

# The engine checkout reviews run from decides: one that predates the table requires no new row, so
# a worker never re-reviews a head its own engine would publish unchanged.
import os
import tempfile

with tempfile.TemporaryDirectory() as engine:
    os.makedirs(os.path.join(engine, "runner"))
    with open(os.path.join(engine, "runner", "admission_policy.py"), "w") as policy:
        policy.write("def decide_from_comments(*a, **k):\n    return {}\n")
    os.environ["TAUCETI_REVIEW_ENGINE_DIR"] = engine
    try:
        got = tc.ReviewState.ledger_clean_head(SourceRS({"head_sha": HEAD, "states": TEN}, GITHUB), 45830)
    finally:
        del os.environ["TAUCETI_REVIEW_ENGINE_DIR"]
print(f"[{'OK ' if got == HEAD else 'XX '}] engine checkout without the table: got={got!r} want={HEAD!r}")
fails += got != HEAD

print(f"\n{'PASS' if not fails else 'FAIL'}: {fails} mismatch(es)")
sys.exit(1 if fails else 0)
