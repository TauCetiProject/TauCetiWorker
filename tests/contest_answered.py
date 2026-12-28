#!/usr/bin/env python3
"""An answered author contest is not pending work until the author contests again or pushes."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import importlib
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tauceti_worker.review_state import (
    ReviewState,
    contest_answer_through,
    contest_is_pending,
    scoreboard_at_head,
)
from tauceti_worker.survey_facts import summarize

survey = importlib.import_module("tauceti_worker.survey")

HEAD = "a" * 40
OTHER = "b" * 40
fails = 0


def check(name, got, want):
    global fails
    ok = got == want
    fails += not ok
    print(f"[{'OK ' if ok else 'BAD'}] {name}: got {got!r} want {want!r}")


def board(head, through, updated, comment_id, *, states=None):
    meta = {
        "head_sha": head,
        "mode": "commit",
        "replies_through": through,
        "states": states or {"placement": "blocking_request", "reuse": "green"},
        "runs": [],
    }
    return {
        "id": comment_id,
        "updated_at": updated,
        "created_at": updated,
        "user": {"login": "reviewer"},
        "body": "<!--tauceti-scoreboard-->\n<!--tauceti-meta:v1 " + __import__("json").dumps(meta) + "-->",
    }


# Current-head watermark, not an older board's, decides whether the contest is open.
old = board(OTHER, 10, "2026-12-25T13:43:16Z", 1)
current = board(HEAD, 30, "2026-12-28T11:20:19Z", 2)
check(
    "current-head board is selected over a newer-looking older head",
    scoreboard_at_head([old, current], HEAD)["replies_through"],
    30,
)
check("an older head's board is not the verdict for this head", scoreboard_at_head([old], HEAD), None)

answered = {"id": 30, "rubric": "placement", "created_at": "2026-12-27T06:26:43Z"}
fresh = {"id": 31, "rubric": "placement", "created_at": "2026-12-28T12:00:00Z"}
check(
    "an answered contest at this head is not pending",
    contest_is_pending(answered, current_meta := scoreboard_at_head([old, current], HEAD), HEAD),
    False,
)
check("a new author contest comment re-opens it", contest_is_pending(fresh, current_meta, HEAD), True)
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

markers = [
    {"id": 40, "body": "<!--tauceti-reply:placement:through:30--> re-reviewed; the finding stands"},
    {"id": 41, "body": "<!--tauceti-reply:reuse:through:20-->"},
]
check("the newest contest-answer marker is the thread watermark", contest_answer_through(markers), 30)
check(
    "a marker covering the reply answers the contest when the board watermark is missing",
    contest_is_pending(answered, {"head_sha": HEAD}, HEAD, marker_through=30),
    False,
)
check(
    "a marker does not cover a newer contest comment",
    contest_is_pending(fresh, {"head_sha": HEAD}, HEAD, marker_through=30),
    True,
)

# Survey: facts carry the current-head board, so an answered contest is not offered.
row = {
    "contract": "tauceti-survey-facts/v1",
    "pr": {
        "number": 10,
        "author": {"login": "author"},
        "headRefOid": HEAD,
        "headRefName": "roadmap/work",
        "headRepositoryOwner": {"login": "author"},
        "headRepository": {"name": "TauCeti"},
        "labels": [{"name": "roadmap/Other"}],
        "mergeable": "MERGEABLE",
        "statusCheckRollup": [{"context": "build", "state": "SUCCESS"}],
        "updatedAt": "2026-12-28T11:28:45Z",
    },
    "review": {
        **summarize([current], []),
        "contest": answered,
        "issue_complete": True,
        "review_complete": True,
    },
}


def offered(facts_row, head=HEAD):
    facts_row = {**facts_row, "pr": {**facts_row["pr"], "headRefOid": head}}
    with tempfile.TemporaryDirectory() as tmp:
        cfg = SimpleNamespace(wid="test", sbcache=Path(tmp) / "sb", store_dir=Path(tmp) / "review", state=Path(tmp))
        gh = SimpleNamespace(
            repo="org/repo",
            open_prs=lambda: [facts_row["pr"]],
            issue_comments=lambda *_: (_ for _ in ()).throw(AssertionError("no issue read")),
            review_comments=lambda *_: (_ for _ in ()).throw(AssertionError("no review read")),
            rebase_requested=lambda *_: False,
            fresh_claim_age=lambda *_: None,
        )
        counters = survey.Counters(cfg)
        with (
            patch.dict(__import__("os").environ, {"TAUCETI_GITHUB_STATE_URL": "https://state.test"}),
            patch("tauceti_worker.github_state.read_survey", return_value=(True, [facts_row])),
            patch.object(survey, "me", return_value="science"),
            patch.object(survey, "can_push", return_value=False),
        ):
            result = survey.survey(cfg, gh, ReviewState(cfg, gh), counters, stages=["review"], cached_only=True)
        return [(c.pr, c.contest, c.contest_reply_id) for c in result.reviewable.actionable]


check("survey does not offer an answered contest", offered(row), [])
reopened = {**row, "review": {**row["review"], "contest": fresh}}
check("survey offers a new author contest comment", offered(reopened), [(10, "placement", 31)])
check("survey offers review again after a new head", offered(row, OTHER), [(10, "", 0)])

print("PASS: answered contests stay closed until a new reply or a new head" if not fails else f"{fails} failed")
raise SystemExit(1 if fails else 0)
