#!/usr/bin/env python3
"""Dependency repair remains actionable past legacy caps, with ordinary gates intact."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import importlib
import json
import os
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
s = importlib.import_module("tauceti_worker.survey")
w = importlib.import_module("tauceti_worker.work_units")
r = importlib.import_module("tauceti_worker.round")
HEAD = "a" * 40


def raw(**changes):
    return (
        dict(
            number=1,
            headRefOid=HEAD,
            headRefName="bump-mathlib/" + "b" * 40,
            headRepositoryOwner={"login": "TauCetiProject"},
            headRepository={"name": "TauCeti"},
            author={"login": "tauceti-review-bot[bot]", "is_bot": True},
            mergeable="MERGEABLE",
            labels=[],
            statusCheckRollup=[{"context": "build", "state": "FAILURE"}],
        )
        | changes
    )


class Reviews:
    def __init__(self, clean=False, contest=None):
        self.clean, self.contest = clean, contest

    def observe(self, prs):
        pass

    def gh_meta(self, *args, **kwargs):
        return s.Meta({"head_sha": HEAD, "states": {"reuse": "blocking_request"}}, "fresh")

    def ledger_clean_head(self, pr):
        return HEAD if self.clean else ""

    def ledger_blocking(self, *args):
        return True

    def newest_contest_reply(self, *args, **kwargs):
        return self.contest


def classify(record, stages, reviews=None, rounds=0, attempts=100):
    with (
        tempfile.TemporaryDirectory() as directory,
        patch.object(s, "me", return_value="me"),
        patch.object(s, "can_push", return_value=True),
    ):
        (Path(directory) / "ledger.json").write_text(
            json.dumps({"prs": {"1": {"rounds": [{"ts": datetime.now(UTC).isoformat()} for _ in range(rounds)]}}})
        )
        return s.survey(
            SimpleNamespace(wid="test", store_dir=Path(directory), state=Path(directory)),
            SimpleNamespace(open_prs=lambda: [record], fresh_claim_age=lambda _: None),
            reviews or Reviews(),
            SimpleNamespace(read=lambda _: attempts),
            stages=stages,
        )


assert classify(raw(), ["bump"]).bump.count == 1
# A pending automatic bump is adapted without waiting for CI, until CI or a local verification passes.
pending = raw(statusCheckRollup=[{"context": "build", "state": "PENDING"}])
assert classify(pending, ["bump"], attempts=0).bump.actionable[0].reason == "bump-mathlib, build pending"
assert classify(raw(statusCheckRollup=[]), ["bump"], attempts=0).bump.count == 1
# One round per pending head; a red head keeps its unlimited retries.
assert not classify(pending, ["bump"], attempts=1).bump.actionable
assert classify(raw(), ["bump"], attempts=1).bump.actionable
# Dispatch re-reads a pending bump and declines it once CI or another worker has settled the head.
candidate = classify(pending, ["bump"], attempts=0).bump.actionable[0]
for rollup, want in [
    ([{"context": "build", "state": "PENDING"}], True),
    ([{"context": "build", "state": "SUCCESS"}], False),
    ([{"context": "build", "state": "PENDING"}, {"context": "self-tested/1", "state": "SUCCESS"}], False),
]:
    fresh = raw(statusCheckRollup=rollup, labels=[] if want else [{"name": "self-tested"}])
    live = SimpleNamespace(gh=SimpleNamespace(pr_view=lambda *_args, f=fresh: f))
    assert w._still_actionable("bump", live, None, candidate) is want, rollup
moved = SimpleNamespace(gh=SimpleNamespace(pr_view=lambda *_args: pending | {"headRefOid": "c" * 40}))
assert not w._still_actionable("bump", moved, None, candidate)
# A head whose build was cut off rather than failed gets one round, like a pending head; a red head
# keeps its retries, and an unreadable status changes nothing.
from tauceti_tools.self_tested import CUT_OFF_DESCRIPTION, HOSTED_TIMEOUT_DESCRIPTION

red = classify(raw(), ["bump"], attempts=1).bump.actionable[0]
for status, want in [
    ({"state": "failure", "description": CUT_OFF_DESCRIPTION}, False),
    ({"state": "failure", "description": HOSTED_TIMEOUT_DESCRIPTION}, False),
    ({"state": "failure", "description": "sandboxed build, audit, or simp-NF lint failed"}, True),
    ({}, True),
]:
    live = SimpleNamespace(gh=SimpleNamespace(commit_status_row=lambda *_args, st=status: st))
    assert w._still_actionable("bump", live, None, red) is want, status
    assert w._still_actionable("bump", live, None, red, explicit=True)
unread = SimpleNamespace(gh=SimpleNamespace(commit_status_row=lambda *_args: 1 / 0))
first = classify(raw(), ["bump"], attempts=0).bump.actionable[0]
assert first.automatic_bump
assert w._still_actionable("bump", unread, None, first)
# A human-authored bump branch keeps its own per-head budget and is not read here.
human = classify(raw(author={"login": "me"}), ["bump"], attempts=1).bump.actionable[0]
assert not human.automatic_bump
assert w._still_actionable("bump", unread, None, human)
assert not classify(raw(statusCheckRollup=[{"context": "build", "state": "SUCCESS"}]), ["bump"]).bump.count
assert not classify(pending | {"author": {"login": "someone"}}, ["bump"]).bump.count
self_tested = pending | {
    "labels": [{"name": "self-tested"}],
    "statusCheckRollup": [{"context": "build", "state": "PENDING"}, {"context": "self-tested/1", "state": "SUCCESS"}],
}
assert not classify(self_tested, ["bump"]).bump.count
assert classify(raw(mergeable="CONFLICTING"), ["rebase"]).rebaseable.count == 1
assert not classify(raw(headRefName="feature"), ["fix-ci"]).red_ci.count
assert not classify(raw(author={"login": "me"}, headRepositoryOwner={"login": "me"}), ["bump"]).bump.count
assert not s.PRInfo.from_json(raw(headRepository={"name": "other"})).automatic_bump
for label in ["keep", "hold", "wip", "human", "do-not-close"]:
    assert not classify(raw(labels=[{"name": label}]), ["bump", "rebase", "review", "fix"]).bump.count
green = raw(statusCheckRollup=[{"context": "build", "state": "SUCCESS"}])
assert classify(green, ["review"]).reviewable.count == 1
assert classify(green, ["review"], rounds=100).reviewable.count == 1
assert (
    classify(
        green | {"headRefName": "feature", "author": {"login": "me"}}, ["review"], rounds=100, attempts=0
    ).reviewable.count
    == 1
)
assert classify(green, ["fix"]).needs_fix.count == 1
contest = {"id": 42, "rubric": "reuse", "created_at": "2026-10-14T00:00:00Z"}
assert classify(green, ["review"], Reviews(clean=True, contest=contest)).reviewable.count == 1
# Dispatch revalidation must apply the same exemption as the survey.
sv = classify(green, ["fix"])
worker = SimpleNamespace(
    cfg=SimpleNamespace(state=Path(tempfile.gettempdir()) / "automatic-bump-test"),
    rs=Reviews(),
    counters=SimpleNamespace(read=lambda _: 100),
    gh=SimpleNamespace(pr_view=lambda *args: {"state": "OPEN", "isDraft": False, "headRefOid": HEAD}),
)
assert w._still_actionable("fix", worker, sv, sv.needs_fix.actionable[0])
# Repair prompts carry the deadline through both host and bubble preparation.
worker.claims = SimpleNamespace(begin_branch_work=lambda *args: True)
worker.rc = SimpleNamespace(deadline=1123)
worker.rs.bust = lambda *args: None
worker.gh.pr_progress_state = lambda _: None
with patch.object(w, "run_in_bubble", return_value=0) as launch:
    assert (
        w._do_fixlike(
            worker,
            sv,
            sv.needs_fix.actionable[0],
            SimpleNamespace(agent_name="Codex"),
            True,
            prompt_file="fix.md",
            label="fix",
        )
        == 0
    )
    prompt = launch.call_args.args[2]
    assert "round ends at" not in prompt and "checkpoint" not in prompt
    assert "anything unpushed is discarded" in prompt
    assert "CI red" in prompt
    assert "You may NOT close this PR" in prompt

# A repair round gets the roadmaps read-only in Bubble, for a roadmap report; without them it still repairs.
roadmap_state = Path(tempfile.mkdtemp(prefix="automatic-bump-roadmap-"))
worker.cfg = SimpleNamespace(state=roadmap_state)


def staged_roadmap(repo, dest):
    dest = Path(dest)
    if (dest / ".git").exists():  # already staged by an earlier round of this test
        return True
    (dest / "TauCetiRoadmap" / "Topology").mkdir(parents=True, exist_ok=True)
    (dest / "TauCetiRoadmap" / "Topology" / "README.md").write_text("# Topology\n")
    git = ["git", "-C", str(dest), "-c", "user.name=t", "-c", "user.email=t@example.org"]
    for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "roadmap"]):
        __import__("subprocess").run([*git, *args], check=True)
    return True


def unreachable(repo, dest):
    raise OSError("no network")


repair = (worker, sv, sv.needs_fix.actionable[0], SimpleNamespace(agent_name="Codex"), True)
with patch.object(w, "run_in_bubble", return_value=0) as launch, patch.object(w, "fetch_ref", staged_roadmap):
    assert w._do_fixlike(*repair, prompt_file="fix.md", label="fix") == 0
    sha = w.roadmap_head(roadmap_state / "refs" / "roadmap")
    assert launch.call_args.kwargs["mounts"] == [f"{roadmap_state / 'refs' / 'roadmap'}:/opt/roadmap:ro"]
    prompt = launch.call_args.args[2]
    assert "checked out read-only at `/opt/roadmap/TauCetiRoadmap`" in prompt
    assert f'"roadmap_sha":"{sha}"' in prompt
    assert '"/opt/round/roadmap-report-check" --roadmaps /opt/roadmap/TauCetiRoadmap <file>' in prompt
    assert "gh api repos/TauCetiProject/TauCetiRoadmap" not in prompt
    assert "post the section and marker on the open issue" not in prompt  # no collecting label configured
# The comment-only repair fallback (a GitHub workspace whose gh cannot edit the description) has a
# working path for a roadmap report: the collecting issue, which review and the job board both read.
with (
    patch.object(w, "run_in_bubble", return_value=0) as launch,
    patch.object(w, "fetch_ref", staged_roadmap),
    patch.dict(os.environ, {"TAUCETI_ROADMAP_REPORT_LABEL": "roadmap-reports"}),
):
    assert w._do_fixlike(*repair, prompt_file="fix.md", label="fix") == 0
    prompt = launch.call_args.args[2]
    assert "If `gh pr edit` refuses to change the description" in prompt
    route = prompt[prompt.index(" If your workspace cannot edit the description, post the section and marker") :]
    assert "gh api repos/TauCetiProject/TauCeti/issues/$n/comments -F body=@<file>" in route
    assert "link that comment in your reply on the finding's thread" in route
    assert "blocked" not in route.split("\n")[0]  # a repair proves the corrected statement: worked-around
for fetch in (unreachable, lambda repo, dest: False):
    with patch.object(w, "run_in_bubble", return_value=0) as launch, patch.object(w, "fetch_ref", fetch):
        assert w._do_fixlike(*repair, prompt_file="fix.md", label="fix") == 0
        assert launch.call_args.kwargs["mounts"] == []
        assert "No roadmap checkout is staged this round" in launch.call_args.args[2]

# Comment-only activity cannot classify an automatic repair as productive.
worker.gh.pr_progress_state = lambda _: {"head": HEAD, "ncomments": 2}
pre = {"head": HEAD, "ncomments": 1, "require_push": True}
assert not w._progressed_direct(worker, sv.needs_fix.actionable[0], pre)
with patch.object(w, "_round_mutated", return_value="reply"):
    assert w._progressed_direct(worker, sv.needs_fix.actionable[0], pre | {"require_push": False})
worker.gh.pr_progress_state = lambda _: {"head": "b" * 40, "ncomments": 2}
assert w._progressed_direct(worker, sv.needs_fix.actionable[0], pre) is None
assert w._progressed_direct(worker, sv.needs_fix.actionable[0], pre | {"published": "b" * 40})

# Deadline begins before preparation, and uses the actual timeout selected by the loop.
with patch.object(r.time, "time", return_value=1000), patch.object(r.subprocess, "Popen") as spawn:
    r.spawn_round([], timeout=123)
    assert float(spawn.call_args.kwargs["env"]["TAUCETI_ROUND_DEADLINE"]) == 1123
with patch.dict(os.environ, {"TAUCETI_ROUND_DEADLINE": "1123"}):
    assert r.RoundContext(SimpleNamespace()).deadline == 1123
print("automatic bump: PASS")
