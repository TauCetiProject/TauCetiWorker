#!/usr/bin/env python3
"""The one candidate a round spends on is re-read from GitHub first.

The survey triages on cached comment reads keyed to each PR's `updatedAt` (see
review_state_freshness), which is what stops a round paying per open PR. That key cannot see a
deleted comment, so the candidate the cascade actually picks is re-read live in dispatch() before
anything that costs money: a peer may have taken the head, the board may have been reviewed since,
the contested reply may be gone. A candidate that no longer stands is DECLINED, which is the
cascade's existing "offered but not taken" path — the round moves to the next candidate rather than
spending on a stale one.

Exit 0 = all cases agree; 1 = a mismatch.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import tauceti_worker as tc

wu = tc.work_units
fails = 0


def check(name, got, want):
    global fails
    ok = got == want
    fails += not ok
    print(f"[{'OK ' if ok else 'BAD'}] {name}: got {got!r} want {want!r}")


HEAD = "abc123"


class FakeRS:
    """The review state as it looks on a LIVE re-read, with a busted() flag so the test can prove the
    cache was dropped rather than consulted."""

    def __init__(self, *, meta=None, clean_head="", contest=None):
        self.meta = meta if meta is not None else tc.Meta({"head_sha": HEAD}, "fresh")
        self._clean_head, self._contest = clean_head, contest
        self.busted, self.forced = [], []

    def bust(self, pr):
        self.busted.append(pr)

    def gh_meta(self, pr, *, force=False):
        self.forced.append(("meta", force))
        return self.meta

    def ledger_clean_head(self, pr):
        return self._clean_head

    def ledger_blocking(self, pr, head):
        return True

    def newest_contest_reply(self, pr, *, force=False):
        self.forced.append(("contest", force))
        return self._contest

    def published_at_head(self, pr, head, *, force=False):
        self.forced.append(("published", force))
        if str(self.meta.data.get("head_sha") or "") == head:
            return self.meta
        return tc.Meta({}, "missing")

    def board_reviewed_at(self, pr, head, meta=None):
        meta = meta if isinstance(meta, dict) else self.meta.data
        return str(meta.get("head_sha") or "") == head and self._clean_head == head


class FakeGH:
    """The PR itself as a live re-read sees it, plus the reaction claim on a contested reply."""

    def __init__(self, *, head=None, state="OPEN", draft=False, view=True, claim_age=None):
        self.view = {"headRefOid": head or HEAD, "isDraft": draft, "state": state} if view else None
        self.claim_age = claim_age

    def pr_view(self, pr, fields):
        return self.view

    def fresh_claim_age(self, comment_id):
        return self.claim_age


def worker(rs, gh=None):
    return SimpleNamespace(
        rs=rs,
        gh=gh or FakeGH(),
        counters=SimpleNamespace(read=lambda key: 0, write=lambda *_: None),
        cfg=SimpleNamespace(wid="test"),
    )


def survey_with(pr=1, build_success=True):
    sv = tc.Survey(worker_id="test")
    sv.open_prs = [
        tc.PRInfo(
            number=pr,
            head_oid=HEAD,
            head_ref="b",
            head_owner="o",
            head_repo="r",
            is_draft=False,
            mergeable="MERGEABLE",
            author="me",
            build_success=build_success,
            build_failed=False,
        )
    ]
    return sv


def still(stage, rs, c=None, sv=None, gh=None, *, explicit=False):
    return wu._still_actionable(
        stage, worker(rs, gh), sv or survey_with(), c or tc.Candidate(1, HEAD, ""), explicit=explicit
    )


# --- review ---------------------------------------------------------------------------------------
rs = FakeRS()
check("a review candidate that still stands is taken", still("review", rs), True)
# Forced past the cache rather than busted-then-read: the cache directory is shared with `status` and
# the dashboard, either of which can republish an entitled record in the gap between the two.
check("...having read every answer live", [f for _, f in rs.forced], [True] * len(rs.forced))
check("...and without busting a cache other processes share", rs.busted, [])

# A shared fresh scoreboard can decline already-reviewed candidates before any
# direct PR-header request. Sixty workers must not spend sixty GraphQL points
# just to rediscover that no review is needed.
with patch.object(FakeGH, "pr_view", side_effect=AssertionError("completed head needs no direct eligibility read")):
    for _ in range(60):
        check("completed head skips its direct header read", still("review", FakeRS(clean_head=HEAD)), False)
# Stale cached verdicts cannot short-circuit the fresh head check.
with patch.object(FakeGH, "pr_view", return_value=FakeGH().view) as headers:
    still("review", FakeRS(meta=tc.Meta({"head_sha": HEAD}, "stale"), clean_head=HEAD))
    check("stale evidence still checks the candidate head", headers.call_count, 1)

for pause in ("hold", "on-hold", "human"):
    gh = FakeGH()
    gh.view["labels"] = [{"name": pause}]
    check("live pause declines review: " + pause, still("review", FakeRS(), gh=gh), False)

# Shared discovery may predate queue intake. The selected live header owns this decision.
for stage in ("review", "fix"):
    gh = FakeGH()
    gh.view["labels"] = [{"name": "bors-staging"}]
    check(f"new queue ownership declines {stage}", still(stage, FakeRS(), gh=gh), False)
    check(f"explicit target overrides queue ownership for {stage}", still(stage, FakeRS(), gh=gh, explicit=True), True)

check("a head reviewed since the survey is declined", still("review", FakeRS(clean_head=HEAD)), False)
carried = FakeRS(meta=tc.Meta({"head_sha": HEAD, "states": {"reuse": "green"}, "runs": []}, "fresh"))
carried.ledger_clean_head = lambda pr: tc.ReviewState.ledger_clean_head(carried, pr)
check("carried verdicts decline dispatch using the real predicate", still("review", carried), False)


contest_c = tc.Candidate(1, HEAD, "", contest="reuse", contest_reply_id=7)
check(
    "a contest whose reply is still there is taken",
    still("review", FakeRS(clean_head=HEAD, contest={"id": 7, "rubric": "reuse"}), contest_c),
    True,
)
check(
    "a contest whose reply vanished is declined",
    still("review", FakeRS(clean_head=HEAD, contest=None), contest_c),
    False,
)
check(
    "a contest answered by a NEWER reply than the one we picked is declined",
    still("review", FakeRS(clean_head=HEAD, contest={"id": 9, "rubric": "reuse"}), contest_c),
    False,
)
# Two ways a peer can take the contest between the survey and the launch.
check(
    "a contest adjudicated by a peer since the survey is declined",
    still(
        "review",
        FakeRS(
            meta=tc.Meta({"head_sha": HEAD, "replies_through": 7}, "fresh"),
            clean_head=HEAD,
            contest={"id": 7, "rubric": "reuse"},
        ),
        contest_c,
    ),
    False,
)
older_meta = FakeRS(
    meta=tc.Meta({"head_sha": "older", "replies_through": 3}, "fresh"),
    clean_head=HEAD,
    contest={"id": 7, "rubric": "reuse"},
)
older_meta.published_at_head = lambda pr, head, force=False: (
    older_meta.forced.append(("published", force)) or tc.Meta({"head_sha": HEAD, "replies_through": 7}, "fresh")
)
check(
    "a contest answered on the current-head board is declined even if gh_meta is an older head",
    still("review", older_meta, contest_c),
    False,
)
check("...having asked for the current-head board live", ("published", True) in older_meta.forced, True)
check(
    "a contest a peer has just claimed with an emoji is declined",
    still(
        "review",
        FakeRS(clean_head=HEAD, contest={"id": 7, "rubric": "reuse"}),
        contest_c,
        gh=FakeGH(claim_age=5),
    ),
    False,
)
check(
    "...but an expired claim does not block it",
    still(
        "review",
        FakeRS(clean_head=HEAD, contest={"id": 7, "rubric": "reuse"}),
        contest_c,
        gh=FakeGH(claim_age=tc.CONTEST_CLAIM_TTL + 1),
    ),
    True,
)

# --- the PR itself, not just its review state -------------------------------------------------------
# Every verdict below describes a commit. If the contributor pushed since the survey, the verdict is
# about a commit that is no longer the head, and _do_fixlike would check the NEW one out and work on it.
for label, gh in (
    ("a head that moved since the survey", FakeGH(head="0" * 40)),
    ("a PR closed since the survey", FakeGH(state="CLOSED")),
    ("a PR turned draft since the survey", FakeGH(draft=True)),
    ("a PR we could not re-read at all", FakeGH(view=False)),
):
    for stage in ("review", "fix"):
        check(
            f"{label} revalidates the {stage} candidate",
            still(stage, FakeRS(), gh=gh),
            None if stage == "fix" and not gh.view else False,
        )


# --- fix ------------------------------------------------------------------------------------------
check("a fix candidate still blocking at head is taken", still("fix", FakeRS()), True)
check(
    "a fix candidate whose board moved off this head is declined",
    still("fix", FakeRS(meta=tc.Meta({"head_sha": "def456"}, "fresh"))),
    False,
)

# A contest that landed after the survey means this scoreboard is about to be re-adjudicated: sending a
# fixer at the identical finding would only burn the per-head budget.
check(
    "a fix candidate contested since the survey is declined",
    still(
        "fix",
        FakeRS(meta=tc.Meta({"head_sha": HEAD, "replies_through": 3}, "fresh"), contest={"id": 9, "rubric": "reuse"}),
    ),
    False,
)
check(
    "a fix candidate whose contest was already adjudicated is taken",
    still(
        "fix",
        FakeRS(meta=tc.Meta({"head_sha": HEAD, "replies_through": 9}, "fresh"), contest={"id": 9, "rubric": "reuse"}),
    ),
    True,
)


# --- a re-read we could not trust is never treated as confirmation --------------------------------
for provenance in ("stale", "fetch_failed"):
    for stage in ("review", "fix"):
        check(
            f"a {provenance} re-read declines the {stage} candidate",
            still(stage, FakeRS(meta=tc.Meta({"head_sha": HEAD}, provenance))),
            None if stage == "fix" else False,
        )

# --- stages that do not read review state are not charged for a re-read ---------------------------
for stage in ("fix-ci", "bump", "roadmap", "progress"):
    rs = FakeRS()
    check(f"{stage} needs no re-read", (still(stage, rs), rs.busted), (True, []))


# The optional source proof is a prelaunch capability, after ordinary writer,
# head, base, draft and pause checks. It cannot itself authorize a candidate.
class ProofGH(FakeGH):
    def __init__(self, *, allowed=True, proof="CONFLICTING", **view):
        super().__init__()
        self.allowed, self.proof, self.calls = allowed, proof, []
        self.view.update(baseRefName="main", mergeable="UNKNOWN", labels=[])
        self.view.update(view)

    def authorize_candidate(self, candidate, *, require_writer=False):
        self.calls.append(("authorize", require_writer))
        return self.allowed

    def resolve_mergeability(self, state, pr, head):
        self.calls.append(("proof", state, pr, head))
        return self.proof


for changes, expected, probe in (
    ({}, True, True),
    ({"allowed": False}, False, False),
    ({"proof": "UNKNOWN"}, False, True),
    ({"state": "CLOSED"}, False, False),
    ({"headRefOid": "other"}, False, False),
    ({"baseRefName": "other"}, False, False),
    ({"isDraft": True}, False, False),
    ({"labels": [{"name": "hold"}]}, False, False),
    ({"labels": [{"name": "bors-staging"}]}, False, False),
    ({"mergeable": "MERGEABLE"}, False, False),
    ({"mergeable": "CONFLICTING"}, True, False),
):
    gh = ProofGH(**changes)
    w = worker(FakeRS(), gh)
    w.cfg.state = Path("/unused-probe-state")
    with patch("tauceti_worker.state_repair.repair_selected"):
        actual = wu._still_actionable("rebase", w, survey_with(), tc.Candidate(1, HEAD))
    check(f"native prelaunch checks {changes}", actual, expected)
    calls = [("authorize", True)] + ([("proof", w.cfg.state, 1, HEAD)] if probe else [])
    check(f"native proof follows authorization {changes}", gh.calls, calls)

gh = ProofGH(labels=[{"name": "bors-staging"}])
w = worker(FakeRS(), gh)
w.cfg.state = Path("/unused-probe-state")
check(
    "explicit rebase overrides live queue ownership",
    wu._still_actionable("rebase", w, survey_with(), tc.Candidate(1, HEAD), explicit=True),
    True,
)

print(f"\n{'PASS' if not fails else 'FAIL'}: {fails} mismatch(es)")
sys.exit(1 if fails else 0)
