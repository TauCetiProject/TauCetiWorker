"""Selection parity, roadmap-first filtering, outage fallback and compact coverage."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import dataclasses
import importlib
import io
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tauceti_worker.github_state import SurveyRows, read_survey
from tauceti_worker.review_state import ReviewState
from tauceti_worker.survey_facts import CONTRACT, summarize

mod = importlib.import_module("tauceti_worker.survey")
head = "a" * 40


def pr(number, area="PDE"):
    return {
        "number": number,
        "author": {"login": "author"},
        "headRefOid": head,
        "headRefName": "roadmap/work",
        "headRepositoryOwner": {"login": "author"},
        "labels": [{"name": "roadmap/" + area}],
        "statusCheckRollup": [{"context": "build", "state": "SUCCESS"}],
    }


with tempfile.TemporaryDirectory() as tmp:
    cfg = SimpleNamespace(wid="test", sbcache=Path(tmp) / "sb", store_dir=Path(tmp) / "review", state=Path(tmp))
    raw = [pr(n) for n in range(1, 5)] + [pr(n, "Topology") for n in range(5, 5005)]
    issues = {
        n: [
            {
                "id": str(n),
                "body": "<!--tauceti-scoreboard--> <!--tauceti-meta:v1 "
                + json.dumps(
                    {
                        "head_sha": head,
                        "runs": []
                        if n == 1
                        else [{"provider": "claude", "verdict": "request_changes" if n == 3 else "approve"}],
                        "states": {"reuse": "blocking_request" if n == 3 else "green"},
                    }
                )
                + "-->",
                "updated_at": "now",
            }
        ]
        for n in range(1, 5)
    }
    issues[2] = []
    issues[4].append(
        {
            "id": "99",
            "body": "<!--tauceti-review-in-progress "
            + json.dumps({"head": head, "expires_at": 9999999999, "providers": ["claude"]})
            + "-->",
        }
    )
    calls = []

    def issue(n):
        assert n < 5, "unrelated roadmap history fetched"
        calls.append(("issue", n))
        return issues[n]

    def review(n):
        assert n < 5, "unrelated roadmap history fetched"
        calls.append(("review", n))
        return []

    gh = SimpleNamespace(
        repo="org/repo",
        open_prs=lambda: raw,
        issue_comments=issue,
        review_comments=review,
        rebase_requested=lambda *_: False,
        fresh_claim_age=lambda *_: None,
    )
    counters = SimpleNamespace(read=lambda _: 0)
    with (
        patch.dict(os.environ, {"TAUCETI_ROADMAP_ONLY": "PDE", "TAUCETI_GITHUB_STATE_URL": "https://state.test"}),
        patch.object(mod, "me", return_value="author"),
        patch.object(mod, "can_push", return_value=False),
    ):
        with patch("tauceti_worker.github_state.read_survey", return_value=(False, None)):
            direct = mod.survey(cfg, gh, ReviewState(cfg, gh), counters, stages=["review", "fix", "rebase"])
        assert len(direct.open_prs) == 4 and calls
        compact = [
            {
                "contract": CONTRACT,
                "pr": p,
                "review": {**summarize(issues[p["number"]], []), "issue_complete": True, "review_complete": True},
            }
            for p in raw[:4]
        ]
        calls.clear()
        rs = ReviewState(cfg, gh)
        with patch("tauceti_worker.github_state.read_survey", return_value=(True, compact)) as gateway:
            optimized = mod.survey(cfg, gh, rs, counters, stages=["review", "fix", "rebase"])
        assert dataclasses.asdict(optimized) == dataclasses.asdict(direct), "optimized path changed task selection"
        assert not calls and gateway.call_count == 1, "compact survey must eliminate per-PR history requests"
        assert 1 not in [c.pr for c in optimized.reviewable.actionable], "carried approvals must not re-enter review"
        # A second worker sees the same complete facts and must also skip the completed head.
        with patch("tauceti_worker.github_state.read_survey", return_value=(True, compact)):
            peer = mod.survey(cfg, gh, ReviewState(cfg, gh), counters, stages=["review"])
        assert 1 not in [c.pr for c in peer.reviewable.actionable]
        # The compact facts reduce every account's boards and name no author. A worker that counts
        # signers' boards only reads such a PR itself before a board can mark its head reviewed.
        for author, reviewed in (("outsider", False), ("Reviewer", True)):
            issues[1][0]["user"] = {"login": author}
            calls.clear()
            with (
                patch.dict(os.environ, {"TAUCETI_SCOREBOARD_SIGNERS": "reviewer"}),
                patch("tauceti_worker.github_state.read_survey", return_value=(True, compact)),
            ):
                state = ReviewState(cfg, gh)
                signed = mod.survey(cfg, gh, state, counters, stages=["review"])
                assert (state.ledger_clean_head(1) == head) is reviewed
            assert (1 not in [c.pr for c in signed.reviewable.actionable]) is reviewed, author
            assert ("issue", 1) in calls and ("issue", 2) not in calls, "only a PR with a board is read again"
        del issues[1][0]["user"]
        calls.clear()
        # A verified local assertion admits review without inventing a green build;
        # missing dedicated policy evidence returns the PR to ordinary CI.
        old_rollup = compact[1]["pr"]["statusCheckRollup"]
        compact[1]["pr"]["statusCheckRollup"] = [
            {"context": "build", "state": "FAILURE"},
            {"context": "self-tested/2", "state": "SUCCESS"},
        ]
        compact[1]["pr"]["labels"].append({"name": "self-tested"})
        with (
            patch("tauceti_worker.github_state.read_survey", return_value=(True, compact)),
        ):
            local = mod.survey(cfg, gh, ReviewState(cfg, gh), counters, stages=["review", "fix-ci"])
        assert 2 in [c.pr for c in local.reviewable.actionable]
        assert not next(p for p in local.open_prs if p.number == 2).build_success
        assert 2 not in [c.pr for c in local.red_ci.actionable]
        compact[1]["pr"]["statusCheckRollup"].pop()
        with patch("tauceti_worker.github_state.read_survey", return_value=(True, compact)):
            ordinary = mod.survey(cfg, gh, ReviewState(cfg, gh), counters, stages=["review"])
        assert 2 in [c.pr for c in ordinary.reviewable.actionable], (
            "persistent label must schedule review without a receipt"
        )
        # PR status posts PR CI's failed `scope` on a self-tested head over the diff-size guards,
        # which admission refuses, so no review is spent on it. The status binds that head only.
        compact[1]["pr"]["statusCheckRollup"].append({"context": "scope", "state": "FAILURE"})
        with patch("tauceti_worker.github_state.read_survey", return_value=(True, compact)):
            oversized = mod.survey(cfg, gh, ReviewState(cfg, gh), counters, stages=["review", "fix-ci"])
        assert 2 not in [c.pr for c in oversized.reviewable.actionable], "a failed scope must not be reviewed"
        assert 2 not in [c.pr for c in oversized.red_ci.actionable], "a self-tested head is never sent to fix-ci"
        compact[1]["pr"]["statusCheckRollup"][-1]["state"] = "SUCCESS"
        with patch("tauceti_worker.github_state.read_survey", return_value=(True, compact)):
            passing = mod.survey(cfg, gh, ReviewState(cfg, gh), counters, stages=["review"])
        assert 2 in [c.pr for c in passing.reviewable.actionable], "only a failed scope withholds review"
        compact[1]["pr"]["statusCheckRollup"].pop()
        compact[1]["pr"]["labels"].pop()
        compact[1]["pr"]["statusCheckRollup"] = old_rollup
        compact[0]["review"]["contest"] = {"id": 101, "rubric": "reuse", "created_at": "now"}
        with patch("tauceti_worker.github_state.read_survey", return_value=(True, compact)):
            contested = mod.survey(cfg, gh, ReviewState(cfg, gh), counters, stages=["review"])
        assert any(c.pr == 1 and c.contest_reply_id == 101 for c in contested.reviewable.actionable)
        compact[0]["review"]["meta"]["replies_through"] = 101
        with patch("tauceti_worker.github_state.read_survey", return_value=(True, compact)):
            answered = mod.survey(cfg, gh, ReviewState(cfg, gh), counters, stages=["review"])
        assert 1 not in [c.pr for c in answered.reviewable.actionable]
        compact[0]["pr"]["headRefOid"] = "b" * 40
        with patch("tauceti_worker.github_state.read_survey", return_value=(True, compact)):
            moved = mod.survey(cfg, gh, ReviewState(cfg, gh), counters, stages=["review"])
        assert 1 in [c.pr for c in moved.reviewable.actionable], "a new head must still get reviewed"
        compact[0]["pr"]["headRefOid"] = head
        with patch(
            "tauceti_worker.github_state.read_survey", return_value=(True, SurveyRows(compact, {"author": 5004}))
        ):
            automatic = mod.survey(cfg, gh, rs, counters, stages=[], selected_roadmap="PDE", count_all_roadmaps=True)
        assert len(automatic.open_prs) == 4 and automatic.n_mine_open == 5004, (
            "early scope must preserve the total automatic authoring cap"
        )
        with (
            patch("tauceti_worker.github_state.read_survey", return_value=(False, None)),
            patch.dict(os.environ, {"TAUCETI_ROADMAP_SKIP": "Topology"}),
        ):
            targeted = mod.survey(cfg, gh, rs, counters, stages=[], numbers=(5,))
        assert [p.number for p in targeted.open_prs] == [5], "explicit targets override roadmap skips"
        rs.seed_survey(compact)
        rs.gh_meta(3, force=True)
        assert calls == [("issue", 3)] and 3 not in rs._survey_facts, (
            "selected-target revalidation cannot reuse an older snapshot"
        )
        calls.clear()
        with patch("tauceti_worker.github_state.read_survey", return_value=(False, None)):
            mod.survey(cfg, gh, ReviewState(cfg, gh), counters, stages=[])
        assert not calls, "authoring-only work must not inspect review histories"
        compact[0]["review"]["review_complete"] = False
        rs.seed_survey(compact)
        calls.clear()
        rs.newest_contest_reply(1)
        assert calls == [("review", 1)], "incomplete coverage is not a confirmed absence"

        # The same prerequisite rows arrive from the compact service without
        # descriptions or a second inventory request, or directly with a body.
        for n in (3, 4):
            raw[n - 1] = {
                **pr(n, "Topology"),
                "body": "Roadmap: Topology\nConsumer roadmap: PDE",
            }
        raw[3]["mergeable"] = "CONFLICTING"
        raw[4]["body"] = (
            "````markdown\n```\nConsumer roadmap: PDE\n```\n"
            "````not a closing fence\nConsumer roadmap: PDE\n`````\n"
            "> Consumer roadmap: PDE\nConsumer roadmap: Algebra\n"
        )
        assert mod.consumer_roadmaps(raw[4]["body"]) == ("Algebra",)
        projected = [
            {
                **row,
                "pr": {
                    **{key: value for key, value in source.items() if key != "body"},
                    "consumer_roadmaps": ["PDE"] if source["number"] in (3, 4) else [],
                },
            }
            for row, source in zip(compact, raw, strict=False)
        ]
        for available, rows in ((False, None), (True, projected)):
            calls.clear()
            payload = {"contract": CONTRACT, "data": rows} if available else None
            with (
                patch("tauceti_worker.github_state.read", return_value=(available, payload)) as gateway,
                patch.object(gh, "open_prs", wraps=gh.open_prs) as inventory,
            ):
                result = mod.survey(cfg, gh, ReviewState(cfg, gh), counters, stages=["fix", "rebase", "review"])
                assert {c.pr for c in result.needs_fix.actionable} == {3}
                assert {c.pr for c in result.rebaseable.actionable} == {4}
                assert not {3, 4} & {c.pr for c in result.reviewable.actionable}
                assert result.n_mine_open == 4
                assert {p.number for p in result.open_prs} == {1, 2, 3, 4}
                calls.clear()
                authoring = mod.survey(cfg, gh, ReviewState(cfg, gh), counters, stages=[])
                assert authoring.n_mine_open == 4 and not calls
                assert all(c.kwargs["consumers"] == "1" for c in gateway.call_args_list)
                assert inventory.call_count == (0 if available else 2)

with patch("tauceti_worker.github_state.read", return_value=(True, {"contract": "future", "data": []})):
    assert read_survey("org/repo") == (False, None), "incompatible empty snapshots must fall back too"
for bad in ({"contest": "invalid"}, {"pr": {"number": 1, "labels": [None]}}):
    row = {
        "contract": CONTRACT,
        "pr": pr(1),
        "review": {**summarize([], []), "issue_complete": True, "review_complete": True},
    }
    if "pr" in bad:
        row["pr"] = bad["pr"]
    else:
        row["review"].update(bad)
    with patch("tauceti_worker.github_state.read", return_value=(True, {"contract": CONTRACT, "data": [row]})):
        assert read_survey("org/repo") == (False, None), "malformed snapshots must fall back"


class Response(io.BytesIO):
    def __init__(self, payload):
        super().__init__(json.dumps(payload).encode())
        self.headers = {}


with (
    tempfile.TemporaryDirectory() as tmp,
    patch.dict(
        os.environ,
        {
            "TAUCETI_GITHUB_SHARED_DIR": tmp,
            "TAUCETI_GITHUB_STATE_URL": "https://state.test",
            "TAUCETI_GITHUB_STATE_TOKEN_FILE": tmp + "/token",
        },
    ),
):
    Path(tmp + "/token").write_text("client")
    for error in (
        HTTPError("https://state.test", 400, "old service", {}, None),
        HTTPError("https://state.test", 403, "auth", {}, None),
        TimeoutError("offline"),
    ):
        with patch("tauceti_worker.github_state.urllib.request.urlopen", side_effect=error):
            assert read_survey("org/repo") == (False, None)
    payload = {
        "version": 1,
        "repository": "org/repo",
        "operation": "survey",
        "status": "ok",
        "complete": True,
        "revision": 1,
        "contract": CONTRACT,
        "data": [],
    }
    with patch("tauceti_worker.github_state.urllib.request.urlopen", return_value=Response(payload)):
        assert read_survey("org/repo") == (True, []), "a confirmed empty roadmap is distinct from an outage"
print(
    "PASS: 5,000 unrelated histories skipped; compact/direct selectors agree; outage and partial coverage retain fallback"
)
