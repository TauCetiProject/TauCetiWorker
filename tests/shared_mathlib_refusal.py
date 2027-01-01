#!/usr/bin/env python3
"""A worker the shared Mathlib policy refuses never selects work that needs shared Mathlib.

Such a round would take its claim and then stop at shared_mathlib.selection() before its agent
started. Work selection reads the same policy and skips those stages, while reviews go on."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import json
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import tauceti_worker as tc
from tauceti_worker import multi_source, shared_mathlib, work_units

checks = []


def check(name, got, want):
    ok = got == want
    print(f"[{'OK ' if ok else 'XX '}] {name}: got={got!r} want={want!r}")
    checks.append(ok)


pool = shared_mathlib.root()
policy = pool / "policy.json"
os.environ["TAUCETI_WORKER_ID"] = "fleet-1"
os.environ.pop("TAUCETI_SHARED_MATHLIB_WORKERS", None)
os.environ.pop("TAUCETI_SHARED_MATHLIB_BUILDS", None)


def write_policy(value):
    shutil.rmtree(pool, ignore_errors=True)
    if value is not None:
        pool.mkdir(parents=True)
        policy.write_text(json.dumps(value))


def pr_survey(*stages, pr=5, final=False):
    sv = tc.Survey(worker_id="test")
    candidate = tc.Candidate(pr, "a" * 40, "test", final_resolution=final)
    for stage in stages:
        sv.kind(stage).actionable.append(candidate)
    return sv


def round_with(sv, only=(), attempts=0):
    """The stages run_round dispatches (dry-run), the exception it raised, and what it logged."""
    seen, logged = [], []
    counters = SimpleNamespace(read=lambda _key: attempts)
    worker = SimpleNamespace(cfg=SimpleNamespace(wid="fleet-1"), gh=None, rs=None, counters=counters)
    raised = None
    with (
        patch.object(work_units, "survey", lambda *_a, **_k: sv),
        patch.object(work_units, "dispatch", lambda stage, *_a, **_k: seen.append(stage) or 0),
        patch.object(work_units, "log", lambda message: logged.append(message)),
    ):
        try:
            work_units.run_round(worker, SimpleNamespace(only=list(only), dry_run=True))
        except (tc.NoProgress, tc.ClaimCollision) as error:
            raised = type(error).__name__
    return seen, raised, logged


def refusal_lines(logged):
    return [line for line in logged if "not allowlisted for shared Mathlib" in line]


check(
    "the stages that prepare a shared Mathlib view",
    sorted(work_units.SHARED_MATHLIB_STAGES),
    ["bump", "fix", "fix-ci", "lint-repair", "overlap-fix", "rebase", "roadmap"],
)
for stage in ("review", "progress", "overlap-scan"):
    check(f"{stage} prepares no shared Mathlib view", stage in work_units.SHARED_MATHLIB_STAGES, False)

# Hosts without an allowlist are unaffected.
for name, value in (("no policy.json", None), ("mode auto", {"mode": "auto"}), ("mode required", {})):
    write_policy(value)
    check(f"{name}: not refused", shared_mathlib.worker_refused(), None)
    seen, _, _ = round_with(pr_survey("fix", "review"))
    check(f"{name}: fix selected before review", seen, ["fix"])

# An allowlisted worker is unaffected.
write_policy({"mode": "auto", "workers": ["other", "fleet-1"]})
check("allowlisted: not refused", shared_mathlib.worker_refused(), None)
seen, _, _ = round_with(pr_survey("fix", "review"))
check("allowlisted: fix selected before review", seen, ["fix"])

# A worker the allowlist leaves out skips every stage that needs shared Mathlib and still reviews.
write_policy({"mode": "auto", "workers": ["other"]})
before = sorted(str(path.relative_to(pool)) for path in pool.rglob("*"))
reason = shared_mathlib.worker_refused()
check(
    "not allowlisted: refused with selection()'s own reason",
    reason,
    "worker is not allowlisted for shared Mathlib, which is required; fix the policy",
)
check("the check writes nothing to the pool", sorted(str(path.relative_to(pool)) for path in pool.rglob("*")), before)
try:
    shared_mathlib.selection(dict(os.environ))
except shared_mathlib.Unavailable as error:
    check("the round's own policy check agrees", str(error), reason)
work_units._shared_mathlib_refusals_logged.clear()
seen, _, logged = round_with(pr_survey("rebase", "lint-repair", "fix-ci", "fix", "review"))
check("not allowlisted: only the review is selected", seen, ["review"])
check("not allowlisted: the refusal is logged once", len(refusal_lines(logged)), 1)
seen, raised, logged = round_with(pr_survey("fix", "fix-ci", "rebase"))
check("not allowlisted: no maintenance and no authoring dispatched", seen, [])
check("not allowlisted: the round finds no eligible work", raised, "NoEligibleWork")
check("the refusal is not logged again in the same process", refusal_lines(logged), [])
seen, raised, _ = round_with(pr_survey())
check("not allowlisted: no roadmap authoring", seen, [])

# The environment's allowlist overrides the policy's, exactly as in selection().
os.environ["TAUCETI_SHARED_MATHLIB_WORKERS"] = "fleet-1"
check("TAUCETI_SHARED_MATHLIB_WORKERS admits the worker", shared_mathlib.worker_refused(), None)
os.environ.pop("TAUCETI_SHARED_MATHLIB_WORKERS")

# The policy is read afresh on each round: allowlisting the worker takes effect without a restart.
write_policy({"mode": "auto", "workers": ["other", "fleet-1"]})
seen, _, _ = round_with(pr_survey("fix", "review"))
check("allowlisted later: fix selected again in the same process", seen, ["fix"])
seen, _, _ = round_with(pr_survey())
check("allowlisted later: roadmap authoring offered again", seen, ["roadmap"])

# Other refusals stay with the round, which reports them: the operator's off switch, a safety stop
# and an unreadable policy are not this worker's allowlist.
write_policy({"mode": "off", "workers": ["other"]})
check("mode off is left to the round", shared_mathlib.worker_refused(), None)
write_policy({"mode": "auto"})
(pool / "safety-stop.json").write_text(json.dumps({"reason": "fixture"}))
check("a safety stop is left to the round", shared_mathlib.worker_refused(), None)
write_policy(None)
pool.mkdir(parents=True)
policy.write_text("{")
check("an unreadable policy is left to the round", shared_mathlib.worker_refused(), None)
for name, value in (
    ("a non-string safety_stop", {"safety_stop": True}),
    ("a huge expires_at", {"expires_at": 10**400}),
):
    write_policy(value)
    check(f"{name} is left to the round", shared_mathlib.worker_refused(), None)

# A checkout whose manifest proves it has no Mathlib is never refused: its view asks no policy.
write_policy({"workers": ["other"]})
checkout = Path(os.environ["TAUCETI_TEST_STATE_ROOT"]) / "checkout"
checkout.mkdir(exist_ok=True)
check("a checkout without a manifest counts as Mathlib", bool(shared_mathlib.worker_refused(checkout=checkout)), True)
(checkout / "lake-manifest.json").write_text(json.dumps({"packages": [{"name": "batteries", "url": "x"}]}))
check("a Mathlib-free checkout is not refused", shared_mathlib.worker_refused(checkout=checkout), None)
(checkout / "lake-manifest.json").write_text(json.dumps({"packages": [{"name": "mathlib", "url": "x"}]}))
check("a Mathlib checkout is refused", bool(shared_mathlib.worker_refused(checkout=checkout)), True)

# A PR at its fix or rebase cap is still offered: dispatch closes it without an agent.
write_policy({"workers": ["other"]})
seen, _, _ = round_with(pr_survey("rebase", "review", final=True))
check("refused: a rebase at its cap is still offered for closing", seen, ["rebase"])
seen, _, _ = round_with(pr_survey("fix", "review", final=True), attempts=tc.MAX_FIX_ATTEMPTS)
check("refused: a fix at its attempt cap is still offered for closing", seen, ["fix"])
seen, _, _ = round_with(pr_survey("fix", "review", final=True), attempts=0)
check("refused: a final fix attempt below the cap is skipped", seen, ["review"])
# ...and dispatch itself refuses the agent round when the cap was not reached after all.
worker = SimpleNamespace(cfg=SimpleNamespace(wid="fleet-1"), gh=None, rs=None, counters=None)
opts = tc.RoundOpts(only=[], agent="claude", work_model="claude", sandbox_host=True, dry_run=False)
with (
    patch.object(work_units, "_build_cache_deferral", return_value=None),
    patch("tauceti_worker.github_outbox.pending_for", return_value=False),
    patch.object(work_units, "_check_stage_read_quota"),
    patch.object(work_units, "_host_agent_binary", return_value=None),
    patch.object(work_units, "_still_actionable", return_value=None),
    patch.object(work_units, "log"),
    patch.dict(os.environ, {"TAUCETI_FLEET_ADMISSION_FILE": ""}),
    patch.object(work_units, "_run_github_stage", side_effect=AssertionError("agent round started")),
):
    check(
        "dispatch declines a refused agent round",
        work_units.dispatch("fix", worker, pr_survey(), tc.Candidate(5, "a" * 40, "x"), opts),
        None,
    )

# A refused fleet focus worker gives up its focus slot for global maintenance and reviews.
write_policy({"workers": ["other"]})
focused = []
with (
    patch.object(work_units, "round_scope", lambda *_a, **_k: ("Area", False, True)),
    patch.object(work_units, "survey", lambda *_a, **_k: pr_survey()),
    patch.object(work_units, "dispatch", lambda stage, *_a, **_k: focused.append(stage) or 0),
    patch.object(work_units, "log"),
):
    original = work_units.run_round

    def unfocused(w, opts, *, use_fleet_focus=True, prepared_survey=None):
        if use_fleet_focus:
            return original(w, opts, use_fleet_focus=use_fleet_focus, prepared_survey=prepared_survey)
        focused.append("global")
        return 0

    with patch.object(work_units, "run_round", unfocused):
        worker = SimpleNamespace(cfg=SimpleNamespace(wid="fleet-1"), gh=None, rs=None, counters=None)
        rc = original(worker, SimpleNamespace(only=[], dry_run=True))
check("refused focus round falls back to global maintenance, not authoring", (rc, focused), (0, ["global"]))

# A round across both forges (multi_source) skips that work and authoring the same way.


def sources_round(github, forgejo, only):
    worker = SimpleNamespace(cfg=SimpleNamespace(wid="fleet-1"), gh=Mock(repo="one/project"), rs=None, counters=None)
    native = SimpleNamespace(cfg=worker.cfg, gh=Mock(repo="one/project"), rs=None, counters=None)
    forgejo.source_actor = object()
    seen = []
    opts = tc.RoundOpts(only=only, agent="claude", work_model="claude", sandbox_host=True, dry_run=True)
    with (
        patch.object(multi_source, "collect", return_value=[("github", worker, github), ("forgejo", native, forgejo)]),
        patch.object(multi_source.random, "shuffle"),
        patch("tauceti_worker.account_pressure.count_account", return_value={"github": 0, "forgejo": 0}),
        patch("tauceti_worker.account_pressure.report"),
        patch.object(multi_source, "log"),
        patch.object(work_units, "log"),
        patch.object(work_units, "github_state_enabled", return_value=False),
        patch.object(work_units, "dispatch", side_effect=lambda stage, *_a, **_k: seen.append(stage) or 0),
    ):
        try:
            multi_source.run_round(worker, opts)
        except (tc.NoProgress, tc.ClaimCollision) as error:
            return seen, type(error).__name__
    return seen, None


write_policy({"workers": ["other"]})
check(
    "multi_source, not allowlisted: the review is selected",
    sources_round(pr_survey("fix", "review"), pr_survey(), ["fix", "review", "roadmap"]),
    (["review"], None),
)
check(
    "multi_source, not allowlisted: no authoring",
    sources_round(pr_survey(), pr_survey(), ["fix", "roadmap"]),
    ([], "NoEligibleWork"),
)
write_policy({"workers": ["other", "fleet-1"]})
check(
    "multi_source, allowlisted: fix selected",
    sources_round(pr_survey("fix", "review"), pr_survey(), ["fix", "review", "roadmap"]),
    (["fix"], None),
)
check(
    "multi_source, allowlisted: authoring offered",
    sources_round(pr_survey(), pr_survey(), ["fix", "roadmap"]),
    (["roadmap"], None),
)

sys.exit(0 if all(checks) else 1)
