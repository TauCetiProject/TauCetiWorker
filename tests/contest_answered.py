#!/usr/bin/env python3
"""An answered author contest is not pending work until the author contests again or pushes."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import importlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tauceti_worker.github_transport import CacheOnlyMiss
from tauceti_worker.github_transport import cache_only as transport_cache_only
from tauceti_worker.review_state import ReviewState, contest_is_pending, scoreboard_at_head
from tauceti_worker.survey_facts import summarize
from tauceti_worker.work_units import _still_actionable

survey = importlib.import_module("tauceti_worker.survey")

HEAD = "a" * 40
OTHER = "b" * 40
fails = 0
SIGNERS = {"TAUCETI_SCOREBOARD_SIGNERS": "reviewer,dga471"}


def check(name, got, want):
    global fails
    ok = got == want
    fails += not ok
    print(f"[{'OK ' if ok else 'BAD'}] {name}: got {got!r} want {want!r}")


def board(head, through, updated, comment_id, *, author="reviewer", states=None):
    meta = {
        "head_sha": head,
        "mode": "commit",
        "states": states or {"placement": "blocking_request", "reuse": "green"},
        "runs": [],
    }
    if through is not None:
        meta["replies_through"] = through
    return {
        "id": comment_id,
        "updated_at": updated,
        "created_at": updated,
        "user": {"login": author},
        "body": "<!--tauceti-scoreboard-->\n<!--tauceti-meta:v1 " + json.dumps(meta) + "-->",
    }


def reply(comment_id, created, rubric="placement"):
    return {"id": comment_id, "rubric": rubric, "created_at": created}


def pr_row(head=HEAD):
    return {
        "number": 10,
        "author": {"login": "author"},
        "headRefOid": head,
        "headRefName": "roadmap/work",
        "headRepositoryOwner": {"login": "author"},
        "headRepository": {"name": "TauCeti"},
        "labels": [{"name": "roadmap/Other"}],
        "mergeable": "MERGEABLE",
        "statusCheckRollup": [{"context": "build", "state": "SUCCESS"}],
        "updatedAt": "2026-12-28T11:28:45Z",
        "isDraft": False,
    }


# Current-head watermark, not an older board's, decides whether the contest is open.
old = board(OTHER, 10, "2026-12-25T13:43:16Z", 1, author="dga471")
current = board(HEAD, 30, "2026-12-28T11:20:19Z", 2)
trusted_through_10 = board(HEAD, 10, "2026-12-28T11:00:00Z", 3)
excluded_through_30 = board(HEAD, 30, "2026-12-28T12:00:00Z", 4, author="outsider")
signers = frozenset({"reviewer", "dga471"})

with patch.dict(os.environ, SIGNERS):
    check(
        "current-head board is selected over a newer-looking older head",
        scoreboard_at_head([old, current], HEAD, signers)["replies_through"],
        30,
    )
    check("an older head's board is not the verdict for this head", scoreboard_at_head([old], HEAD, signers), None)
    check(
        "an excluded newer same-head board is not the current-head verdict",
        scoreboard_at_head([trusted_through_10, excluded_through_30], HEAD, signers)["replies_through"],
        10,
    )

answered = reply(30, "2026-12-27T06:26:43Z")
fresh = reply(31, "2026-12-28T12:00:00Z")
pending_20 = reply(20, "2026-12-28T11:30:00Z")
check(
    "an answered contest at this head is not pending",
    contest_is_pending(answered, scoreboard_at_head([old, current], HEAD), HEAD),
    False,
)
check(
    "a new author contest comment re-opens it",
    contest_is_pending(fresh, scoreboard_at_head([old, current], HEAD), HEAD),
    True,
)
check(
    "a board for another head does not answer this head's contest",
    contest_is_pending(answered, {"head_sha": OTHER, "replies_through": 30}, HEAD),
    True,
)
check(
    "an older board's lower watermark does not keep a covered reply pending",
    contest_is_pending(answered, {"head_sha": HEAD, "replies_through": 30}, HEAD),
    False,
)
check(
    "a marker-shaped comment is not a watermark when the board has none",
    contest_is_pending(answered, {"head_sha": HEAD}, HEAD),
    True,
)


def offered_direct(comments, contest, head=HEAD, *, cached_only=False, reviews=None):
    row = pr_row(head)
    reviews = [] if reviews is None else reviews
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {**SIGNERS, "TAUCETI_GITHUB_STATE_URL": ""}):
        cfg = SimpleNamespace(wid="test", sbcache=Path(tmp) / "sb", store_dir=Path(tmp) / "review", state=Path(tmp))
        gh = SimpleNamespace(
            repo="org/repo",
            open_prs=lambda: [row],
            issue_comments=lambda *_: comments,
            review_comments=lambda *_: reviews,
            rebase_requested=lambda *_: False,
            fresh_claim_age=lambda *_: None,
        )
        counters = survey.Counters(cfg)
        rs = ReviewState(cfg, gh)
        rs.seed_survey([])
        with (
            patch.object(survey, "me", return_value="science"),
            patch.object(survey, "can_push", return_value=False),
            patch.object(ReviewState, "newest_contest_reply", lambda self, pr, force=False: contest),
        ):
            result = survey.survey(cfg, gh, rs, counters, stages=["review"], cached_only=cached_only)
        return [(c.pr, c.contest, c.contest_reply_id) for c in result.reviewable.actionable]


def offered_compact(comments, contest, head=HEAD):
    facts = {**summarize(comments, []), "contest": contest, "issue_complete": True, "review_complete": True}
    facts_row = {"contract": "tauceti-survey-facts/v1", "pr": pr_row(head), "review": facts}
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.dict(os.environ, {**SIGNERS, "TAUCETI_GITHUB_STATE_URL": "https://state.test"}),
    ):
        cfg = SimpleNamespace(wid="test", sbcache=Path(tmp) / "sb", store_dir=Path(tmp) / "review", state=Path(tmp))
        reads = []

        def issue(pr):
            reads.append(pr)
            return comments

        gh = SimpleNamespace(
            repo="org/repo",
            open_prs=lambda: [facts_row["pr"]],
            issue_comments=issue,
            review_comments=lambda *_: [],
            rebase_requested=lambda *_: False,
            fresh_claim_age=lambda *_: None,
        )
        counters = survey.Counters(cfg)
        with (
            patch("tauceti_worker.github_state.read_survey", return_value=(True, [facts_row])),
            patch.object(survey, "me", return_value="science"),
            patch.object(survey, "can_push", return_value=False),
        ):
            result = survey.survey(cfg, gh, ReviewState(cfg, gh), counters, stages=["review"], cached_only=True)
        return [(c.pr, c.contest, c.contest_reply_id) for c in result.reviewable.actionable], reads


# #69106: current-head trusted board answered the contest; an older trusted board remains.
check(
    "direct survey does not offer an answered contest beside an older trusted board",
    offered_direct([old, current], answered),
    [],
)
check(
    "direct survey offers a new author contest comment", offered_direct([old, current], fresh), [(10, "placement", 31)]
)
check(
    "direct survey offers review again after a new head", offered_direct([old, current], answered, OTHER), [(10, "", 0)]
)

compact_answered, compact_reads = offered_compact([old, current], answered)
check("compact survey does not offer an answered contest", compact_answered, [])
check("compact survey of a signed current-head board needs no history read", compact_reads, [])
compact_fresh, _ = offered_compact([old, current], fresh)
check("compact survey offers a new author contest comment", compact_fresh, [(10, "placement", 31)])
compact_moved, moved_reads = offered_compact([old, current], answered, OTHER)
check("compact survey offers review again after a new head", compact_moved, [(10, "", 0)])
check("ordinary new-head review does not fetch contest history", moved_reads, [])

# Finding 1: an excluded newer same-head board must not close a trusted contest.
excluded_history = [trusted_through_10, excluded_through_30]
check(
    "direct survey still offers a contest an excluded board claims to answer",
    offered_direct(excluded_history, pending_20),
    [(10, "placement", 20)],
)
compact_excluded, excluded_reads = offered_compact(excluded_history, pending_20)
check(
    "compact survey still offers a contest an excluded board claims to answer",
    compact_excluded,
    [(10, "placement", 20)],
)
check("compact signer settlement reads the PR whose newest board is excluded", excluded_reads, [10])


def native_new_head_reads():
    """Native cache-only classification after an index hit must not fetch issue comments."""
    comments = [board(OTHER, 10, "2026-12-25T13:43:16Z", 1)]
    reads = []
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {**SIGNERS, "TAUCETI_GITHUB_STATE_URL": ""}):
        cfg = SimpleNamespace(wid="test", sbcache=Path(tmp) / "sb", store_dir=Path(tmp) / "review", state=Path(tmp))

        def issue(pr):
            if transport_cache_only():
                raise CacheOnlyMiss("no current source observation")
            reads.append(("issue", pr))
            return comments

        gh = SimpleNamespace(
            repo="org/repo",
            direct_source=True,
            cache_namespace="a" * 64,
            ttl=60,
            binding_current=lambda: True,
            invalidate=lambda *_: None,
            issue_comments=issue,
            review_comments=lambda *_: [],
            rebase_requested=lambda *_: False,
            fresh_claim_age=lambda *_: None,
        )
        rs = ReviewState(cfg, gh)
        pr = survey.PRInfo.from_json(pr_row())
        rs.observe([pr])
        rs.gh_meta(10, force=True)
        reads.clear()
        sv = survey.Survey(worker_id="test")
        sv.open_prs = [pr]
        sv.me_login = "science"
        with (
            rs.cache_only(),
            patch.object(survey, "me", return_value="science"),
            patch.object(survey, "can_push", return_value=False),
        ):
            survey.classify_survey(
                cfg,
                gh,
                rs,
                survey.Counters(cfg),
                sv,
                enabled={"review"},
                cached_only=True,
                review_without_ci=True,
            )
        offered = [(c.pr, c.contest, c.contest_reply_id) for c in sv.reviewable.actionable]
        return offered, reads


native_offered, native_reads = native_new_head_reads()
check("native cache-only classification of an ordinary new head offers review", native_offered, [(10, "", 0)])
check("native cache-only classification after an index hit sends no issue-comment request", native_reads, [])


def native_published_at_head_budget():
    comments = [board(HEAD, 30, "2026-12-25T13:43:16Z", 1), board(OTHER, 10, "2026-12-28T11:20:19Z", 2)]
    reads = []
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {**SIGNERS, "TAUCETI_GITHUB_STATE_URL": ""}):
        cfg = SimpleNamespace(wid="test", sbcache=Path(tmp) / "sb", store_dir=Path(tmp) / "review", state=Path(tmp))

        def issue(pr):
            if transport_cache_only():
                raise CacheOnlyMiss("no current source observation")
            reads.append(pr)
            return comments

        gh = SimpleNamespace(
            repo="org/repo",
            direct_source=True,
            cache_namespace="a" * 64,
            ttl=60,
            binding_current=lambda: True,
            invalidate=lambda *_: None,
            issue_comments=issue,
            review_comments=lambda *_: [],
        )
        rs = ReviewState(cfg, gh)
        pr = survey.PRInfo.from_json(pr_row())
        rs.observe([pr])
        # Index the newest board only, as a force read of gh_meta would, then drop the raw history.
        rs.gh_meta(10, force=True)
        reads.clear()
        with rs.cache_only():
            return rs.published_at_head(10, HEAD).provenance, reads


budget_provenance, budget_reads = native_published_at_head_budget()
check("native cache-only current-head lookup defers instead of fetching history", budget_provenance, "deferred")
check("that cache-only miss sends no issue-comment request", budget_reads, [])


def dispatch_fixture(comments, reviews, *, contest_id=30, rubric="reuse"):
    directory = tempfile.TemporaryDirectory()
    root = Path(directory.name)
    cfg = SimpleNamespace(wid="test", sbcache=root / "sb", store_dir=root / "review", state=root)
    gh = SimpleNamespace(
        repo="org/repo",
        issue_comments=lambda *_: comments,
        review_comments=lambda *_: reviews,
        rebase_requested=lambda *_: False,
        fresh_claim_age=lambda *_: None,
        pr_view=lambda *_a, **_k: {"headRefOid": HEAD, "isDraft": False, "state": "OPEN", "labels": []},
    )
    counters = survey.Counters(cfg)
    rs = ReviewState(cfg, gh)
    worker = SimpleNamespace(rs=rs, gh=gh, counters=counters, cfg=cfg)
    candidate = survey.Candidate(10, HEAD, "", contest=rubric, contest_reply_id=contest_id)
    sv = survey.Survey(worker_id="test")
    sv.open_prs = [
        survey.PRInfo(
            number=10,
            head_oid=HEAD,
            head_ref="b",
            head_owner="o",
            head_repo="r",
            is_draft=False,
            mergeable="MERGEABLE",
            author="author",
            build_success=True,
            build_failed=False,
        )
    ]
    return directory, worker, sv, candidate, counters


def contest_thread(reply_id, rubric="reuse", created="2026-12-28T11:00:00Z"):
    return [
        {"id": 1, "body": f"<!--tauceti-rubric:{rubric}--> finding", "user": {"login": "reviewer"}},
        {
            "id": reply_id,
            "in_reply_to_id": 1,
            "body": "this placement is wrong",
            "user": {"login": "author"},
            "created_at": created,
        },
    ]


# Finding 2: an outsider marker on another rubric/thread does not close a contest.
no_watermark = board(HEAD, None, "2026-12-28T11:20:19Z", 2)
outsider_marker = {
    "id": 99,
    "in_reply_to_id": 50,
    "body": "<!--tauceti-reply:placement:through:30-->",
    "user": {"login": "outsider"},
}
directory, worker, sv, candidate, counters = dispatch_fixture(
    [no_watermark], contest_thread(30) + [outsider_marker], contest_id=30
)
with directory, patch.dict(os.environ, SIGNERS):
    taken = _still_actionable("review", worker, sv, candidate)
    receipt = counters.unchanged_review_at(10, HEAD)
check("dispatch still reviews a contest an untrusted unrelated marker claims to answer", taken, True)
check("that dispatch writes no unchanged-review receipt", receipt, None)


# Finding 3: a reply that arrives during the evidence reads stays eligible.
watermarked = board(HEAD, 30, "2026-12-28T11:20:19Z", 2)
directory, worker, sv, candidate, counters = dispatch_fixture([watermarked], contest_thread(30), contest_id=30)
start = 1_800_000_000.0
clock = {"now": start}


def timed_reply(self, pr, force=False):
    clock["now"] = start + 10
    return reply(30, "2026-12-28T11:00:00Z", "reuse")


with (
    directory,
    patch.dict(os.environ, SIGNERS),
    patch.object(time, "time", lambda: clock["now"]),
    patch.object(ReviewState, "newest_contest_reply", timed_reply),
):
    taken = _still_actionable("review", worker, sv, candidate)
    receipt = json.loads((Path(worker.cfg.state) / "review-unchanged-10.json").read_text())
check("dispatch skips a contest the current-head board already answered", taken, False)
check("the completion receipt is stamped before the contest reads", receipt["at"], start)

# Next partial cached survey must still offer reply 32, created during the reads.
later = reply(32, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(start + 5)), "reuse")
facts_row = {
    "contract": "tauceti-survey-facts/v1",
    "pr": pr_row(),
    "review": {
        "meta": None,
        "contest": later,
        "issue_complete": False,
        "review_complete": False,
    },
}
with (
    tempfile.TemporaryDirectory() as tmp,
    patch.dict(os.environ, {**SIGNERS, "TAUCETI_GITHUB_STATE_URL": "https://state.test"}),
):
    cfg = SimpleNamespace(wid="test", sbcache=Path(tmp) / "sb", store_dir=Path(tmp) / "review", state=Path(tmp))
    Path(cfg.state, "review-unchanged-10.json").write_text(json.dumps({"head": HEAD, "at": receipt["at"]}))
    gh = SimpleNamespace(
        repo="org/repo",
        open_prs=lambda: [facts_row["pr"]],
        issue_comments=lambda *_: (_ for _ in ()).throw(AssertionError("no issue read")),
        review_comments=lambda *_: (_ for _ in ()).throw(AssertionError("no review read")),
        rebase_requested=lambda *_: False,
        fresh_claim_age=lambda *_: None,
    )
    with (
        patch("tauceti_worker.github_state.read_survey", return_value=(True, [facts_row])),
        patch.object(survey, "me", return_value="science"),
        patch.object(survey, "can_push", return_value=False),
        patch.object(time, "time", lambda: start + 20),
        patch.object(survey.time, "time", lambda: start + 20),
    ):
        result = survey.survey(cfg, gh, ReviewState(cfg, gh), survey.Counters(cfg), stages=["review"], cached_only=True)
    offered_later = [(c.pr, c.contest, c.contest_reply_id) for c in result.reviewable.actionable]
check(
    "a reply that arrived during the answered-contest reads is offered next survey", offered_later, [(10, "reuse", 32)]
)

print("PASS: answered contests stay closed until a new reply or a new head" if not fails else f"{fails} failed")
raise SystemExit(1 if fails else 0)
