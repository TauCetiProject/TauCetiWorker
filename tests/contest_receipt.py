#!/usr/bin/env python3
"""A stale mirrored scoreboard must not reopen a contest the unchanged-review receipt already closed.

#69106: github-state served a pre-edit board whose integer replies_through sat below the author
reply. Survey consulted the receipt only when the watermark was missing, and dispatch force=True
still read the mirror. The engine, reading GitHub directly, kept returning unchanged.
"""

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
from tauceti_worker.github_transport import direct_reads
from tauceti_worker.review_state import ReviewState
from tauceti_worker.survey_facts import summarize
from tauceti_worker.work_units import _still_actionable

survey = importlib.import_module("tauceti_worker.survey")

HEAD = "64dfeb0b4e57699394866f8c374691156313cf12"
STALE_HEAD = "f76dbb6fa01d32f342e31ffd1a9a67826b2e6fed"
OTHER = "452f0da9953d423585bf44b95245d292d29980fe"
REPLY_ID = 5064876655
NOW = time.time()
RECEIPT_AT = NOW - 60
REPLY_AT = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - 3600))
NEW_REPLY_AT = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - 10))
fails = 0


def check(name, got, want):
    global fails
    ok = got == want
    fails += not ok
    print(f"[{'OK ' if ok else 'BAD'}] {name}: got {got!r} want {want!r}")


def board(head, through, updated, comment_id):
    meta = {
        "head_sha": head,
        "mode": "commit",
        "replies_through": through,
        "states": {"placement": "blocking_request", "reuse": "green"},
        "runs": [],
    }
    return {
        "id": comment_id,
        "updated_at": updated,
        "created_at": updated,
        "user": {"login": "sqrt-of-2"},
        "body": "<!--tauceti-scoreboard-->\n<!--tauceti-meta:v1 " + json.dumps(meta) + "-->",
    }


STALE = board(STALE_HEAD, 5062631844, "2026-12-27T04:01:00Z", 8095780847)
FRESH = board(HEAD, REPLY_ID, "2026-12-28T11:20:19Z", 8095780847)
REPLY = {"id": REPLY_ID, "rubric": "placement", "created_at": REPLY_AT}
NEW_REPLY = {"id": REPLY_ID + 10, "rubric": "placement", "created_at": NEW_REPLY_AT}


def pr_row(head=HEAD):
    return {
        "number": 69106,
        "author": {"login": "anhhuyalex"},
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


def offered(comments, contest, *, head=HEAD, receipt=None, receipt_head=None, through=None):
    facts = {**summarize(comments, []), "contest": contest, "issue_complete": True, "review_complete": True}
    row = {"contract": "tauceti-survey-facts/v1", "pr": pr_row(head), "review": facts}
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.dict(os.environ, {"TAUCETI_GITHUB_STATE_URL": "https://state.test"}),
    ):
        cfg = SimpleNamespace(wid="test", sbcache=Path(tmp) / "sb", store_dir=Path(tmp) / "review", state=Path(tmp))
        if receipt is not None:
            payload = {"head": receipt_head or head, "at": receipt}
            if through is not None:
                payload["through"] = through
            Path(tmp, "review-unchanged-69106.json").write_text(json.dumps(payload))
        gh = SimpleNamespace(
            repo="org/repo",
            open_prs=lambda: [row["pr"]],
            issue_comments=lambda *_: comments,
            review_comments=lambda *_: [],
            rebase_requested=lambda *_: False,
            fresh_claim_age=lambda *_: None,
        )
        with (
            patch("tauceti_worker.github_state.read_survey", return_value=(True, [row])),
            patch.object(survey, "me", return_value="science"),
            patch.object(survey, "can_push", return_value=False),
        ):
            result = survey.survey(
                cfg, gh, ReviewState(cfg, gh), survey.Counters(cfg), stages=["review"], cached_only=True
            )
        return [(c.pr, c.contest, c.contest_reply_id, c.reason) for c in result.reviewable.actionable]


check(
    "stale pre-edit board without a receipt still offers ordinary review",
    offered([STALE], REPLY),
    [(69106, "", 0, "ready for review, head not cleanly reviewed")],
)
check(
    "stale integer watermark plus receipt coverage of the reply offers nothing",
    offered([STALE], REPLY, receipt=RECEIPT_AT, through=REPLY_ID),
    [],
)
check(
    "a reply past the recorded coverage is still offered",
    offered([STALE], NEW_REPLY, receipt=RECEIPT_AT, through=REPLY_ID),
    [(69106, "placement", NEW_REPLY["id"], "author contest on placement")],
)
check(
    "a partial-round receipt covering only reply 20 leaves reply 30 pending",
    offered(
        [board(HEAD, 20, "2026-12-28T11:20:19Z", 9)],
        {"id": 30, "rubric": "reuse", "created_at": REPLY_AT},
        receipt=RECEIPT_AT,
        through=20,
    ),
    [(69106, "reuse", 30, "author contest on reuse")],
)
check(
    "a new head is reviewed even when an old receipt remains",
    offered([STALE], REPLY, head=OTHER, receipt=RECEIPT_AT, receipt_head=HEAD),
    [(69106, "", 0, "ready for review, head not cleanly reviewed")],
)
check(
    "a fresh current-head board covering the reply offers nothing",
    offered([FRESH], REPLY),
    [],
)


def dispatch_with_mirror(stale_comments, fresh_comments, contest):
    directory = tempfile.TemporaryDirectory()
    root = Path(directory.name)
    cfg = SimpleNamespace(wid="test", sbcache=root / "sb", store_dir=root / "review", state=root)
    reads = []

    def issue_comments(_pr):
        source = "direct" if direct_reads() else "mirror"
        reads.append(source)
        return list(fresh_comments if source == "direct" else stale_comments)

    gh = SimpleNamespace(
        repo="org/repo",
        issue_comments=issue_comments,
        review_comments=lambda *_: [
            {"id": 5064378736, "body": "<!--tauceti-rubric:placement--> finding", "user": {"login": "sqrt-of-2"}},
            {
                "id": contest["id"],
                "in_reply_to_id": 5064378736,
                "body": "Fixed",
                "user": {"login": "anhhuyalex"},
                "created_at": contest["created_at"],
            },
        ],
        rebase_requested=lambda *_: False,
        fresh_claim_age=lambda *_: None,
        pr_view=lambda *_a, **_k: {"headRefOid": HEAD, "isDraft": False, "state": "OPEN", "labels": []},
    )
    worker = SimpleNamespace(rs=ReviewState(cfg, gh), gh=gh, counters=survey.Counters(cfg), cfg=cfg)
    candidate = survey.Candidate(69106, HEAD, "", contest="placement", contest_reply_id=contest["id"])
    sv = survey.Survey(worker_id="test")
    sv.open_prs = [
        survey.PRInfo(
            number=69106,
            head_oid=HEAD,
            head_ref="b",
            head_owner="o",
            head_repo="r",
            is_draft=False,
            mergeable="MERGEABLE",
            author="anhhuyalex",
            build_success=True,
            build_failed=False,
        )
    ]
    return directory, worker, sv, candidate, reads


directory, worker, sv, candidate, reads = dispatch_with_mirror([STALE], [FRESH], REPLY)
with directory:
    taken = _still_actionable("review", worker, sv, candidate)
check("dispatch with a stale mirror and a fresh direct board skips the answered contest", taken, False)
check("that dispatch read issue comments directly", "direct" in reads, True)
check("survey-style mirror reads are not required for the skip", reads.count("direct") >= 1, True)

directory, worker, sv, candidate, reads = dispatch_with_mirror([STALE], [STALE], NEW_REPLY)
with directory:
    taken = _still_actionable("review", worker, sv, candidate)
check("dispatch still takes a contest the fresh board has not answered", taken, True)


# Finding 1: survey's ordinary candidate, from a stale previous-head board, must be
# reclassified by dispatch's direct read when a live contest is still pending.
def survey_then_dispatch(mirror_board, live_board, reply):
    directory = tempfile.TemporaryDirectory()
    root = Path(directory.name)
    cfg = SimpleNamespace(wid="test", sbcache=root / "sb", store_dir=root / "review", state=root)
    facts = {
        **summarize([mirror_board], []),
        "contest": reply,
        "issue_complete": True,
        "review_complete": True,
    }
    row = {"contract": "tauceti-survey-facts/v1", "pr": pr_row(), "review": facts}

    def issue_comments(_pr):
        return [live_board] if direct_reads() else [mirror_board]

    gh = SimpleNamespace(
        repo="org/repo",
        open_prs=lambda: [row["pr"]],
        issue_comments=issue_comments,
        review_comments=lambda *_: [
            {"id": 1, "body": "<!--tauceti-rubric:placement--> finding", "user": {"login": "sqrt-of-2"}},
            {
                "id": reply["id"],
                "in_reply_to_id": 1,
                "body": "Fixed",
                "user": {"login": "anhhuyalex"},
                "created_at": reply["created_at"],
            },
        ],
        rebase_requested=lambda *_: False,
        fresh_claim_age=lambda *_: None,
        pr_view=lambda *_a, **_k: {"headRefOid": HEAD, "isDraft": False, "state": "OPEN", "labels": []},
    )
    with (
        patch.dict(os.environ, {"TAUCETI_GITHUB_STATE_URL": "https://state.test"}),
        patch("tauceti_worker.github_state.read_survey", return_value=(True, [row])),
        patch.object(survey, "me", return_value="science"),
        patch.object(survey, "can_push", return_value=False),
    ):
        surveyed = survey.survey(
            cfg, gh, ReviewState(cfg, gh), survey.Counters(cfg), stages=["review"], cached_only=True
        )
    candidate = surveyed.reviewable.actionable[0]
    worker = SimpleNamespace(rs=ReviewState(cfg, gh), gh=gh, counters=survey.Counters(cfg), cfg=cfg)
    taken = _still_actionable("review", worker, surveyed, candidate)
    return directory, candidate, taken


live_pending = board(HEAD, 10, "2026-12-28T11:20:19Z", 8095780847)
pending_reply = {"id": 20, "rubric": "placement", "created_at": REPLY_AT}
directory, candidate, taken = survey_then_dispatch(STALE, live_pending, pending_reply)
with directory:
    check(
        "survey of a stale previous-head board emits an ordinary candidate",
        (candidate.pr, candidate.reason),
        (69106, "ready for review, head not cleanly reviewed"),
    )
    check(
        "dispatch reclassifies that ordinary candidate as the live pending contest",
        (taken, candidate.contest, candidate.contest_reply_id),
        (True, "placement", 20),
    )

directory, worker, sv, candidate, reads = dispatch_with_mirror([FRESH], [FRESH], REPLY)
with directory:
    taken = _still_actionable("review", worker, sv, candidate)
    receipt = json.loads((Path(worker.cfg.state) / "review-unchanged-69106.json").read_text())
check("dispatch skips a contest the fresh board already answered", taken, False)
check("the completion receipt records the board coverage", receipt.get("through"), REPLY_ID)

print("PASS: stale mirrored boards do not reopen a receipt-closed contest" if not fails else f"{fails} failed")
raise SystemExit(1 if fails else 0)
