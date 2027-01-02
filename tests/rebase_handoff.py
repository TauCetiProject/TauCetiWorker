#!/usr/bin/env python3
"""A trusted head-bound request reaches only the tending worker, with bounded retries."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import importlib
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tauceti_worker.github import GitHub

survey_mod = importlib.import_module("tauceti_worker.survey")
HEAD = "a" * 40


def request(head=HEAD, author="tauceti-review-bot[bot]"):
    return {"author": author, "body": f"Merge-queue recovery for head `{head[:7]}`.\n\n<!--tauceti-rebase:v1 {head}-->"}


def test_trusted_paginated_comments():
    gh = GitHub()
    with patch.object(gh, "issue_comments") as call:
        for rows, expected in [
            ([request(author="peer"), request()], True),
            ([request(author="peer")], False),
            ([request(author="tau-ceti-bors[bot]")], True),
            ([request(author="tau-ceti-bors")], False),
            ([request("b" * 40)], False),
            ([{**request(), "body": request()["body"].replace("tauceti-rebase", "tauceti-merge-stalled")}], False),
            ([{**request(), "body": "Quoted text\n" + request()["body"]}], False),
            ([{"author": "tauceti-review-bot[bot]", "body": None}], False),
            ([{"author": "tauceti-review-bot[bot]", "body": []}], False),
            ([None, [], request()], True),
        ]:
            call.return_value = [
                {**row, "user": {"login": row["author"]}} if isinstance(row, dict) else row for row in rows
            ]
            assert gh.rebase_requested(1, HEAD) is expected, rows
            assert bool(gh.rebase_request_body(1, HEAD)) is expected, rows
        call.return_value = [
            {**request(), "user": {"login": request()["author"]}, "body": request()["body"] + "\n" + "x" * 32768}
        ]
        assert gh.rebase_requested(1, HEAD)
        assert not gh.rebase_request_body(1, HEAD)
        call.return_value = None
        assert not gh.rebase_requested(1, HEAD)
        call.reset_mock()
        assert not gh.rebase_requested(1, "invalid")
        call.assert_not_called()


def pr(number, *, author="me", labels=("needs-rebase",), head=HEAD, conflicting=False):
    return {
        "number": number,
        "headRefOid": head,
        "headRefName": "feature",
        "headRepositoryOwner": {"login": author},
        "headRepository": {"name": "TauCeti"},
        "author": {"login": author},
        "statusCheckRollup": [],
        "mergeable": "CONFLICTING" if conflicting else "MERGEABLE",
        "labels": [{"name": label} for label in labels],
    }


def test_survey_ownership_head_pause_and_budget():
    raw = [
        pr(1),
        pr(2, author="peer"),
        pr(3, labels=()),
        pr(4, labels=("needs-rebase", "keep")),
        pr(5, head="b" * 40),
        pr(6),
        pr(7, labels=(), conflicting=True),
        pr(8, labels=("hold",), conflicting=True),
    ]
    gh = GitHub()
    counters = SimpleNamespace(read=lambda name: survey_mod.MAX_REBASE_ATTEMPTS if name == "rebase-pr-6" else 0)
    with (
        patch.object(survey_mod, "me", return_value="me"),
        patch.object(survey_mod, "can_push", side_effect=AssertionError("no canonical bot PRs")),
        patch.object(gh, "open_prs", return_value=raw),
        patch.object(
            gh, "issue_comments", return_value=[{**request(), "user": {"login": request()["author"]}}]
        ) as calls,
    ):
        sv = survey_mod.survey(SimpleNamespace(wid="test"), gh, None, counters, deep=False)
    assert [c.pr for c in sv.rebaseable.actionable] == [1, 7]
    assert [c.pr for c in sv.rebaseable.suppressed] == [6]
    assert all(c.budget == survey_mod.MAX_REBASE_ATTEMPTS for c in sv.rebaseable.actionable)
    assert calls.call_count == 3  # only our labelled, unpaused PRs need comment reads


def test_verified_progress_restores_budget_without_unbounded_retries():
    gh = GitHub()
    raw = pr(17, labels=())
    raw["statusCheckRollup"] = [{"context": "build", "state": "SUCCESS", "startedAt": "2026-10-12T00:00:00Z"}]
    with tempfile.TemporaryDirectory() as directory:
        counters = survey_mod.Counters(SimpleNamespace(state=Path(directory)))
        counters.write("rebase-pr-17", 3)
        with (
            patch.object(survey_mod, "me", return_value="me"),
            patch.object(gh, "open_prs", return_value=[raw]),
            patch.object(gh, "rebase_requested", return_value=True) as requests,
        ):
            cfg = SimpleNamespace(wid="test")
            # Observe the repaired head while healthy, before later main movement.
            survey_mod.survey(cfg, gh, None, counters, deep=False)
            epoch = counters.rebase_budget_key(17)
            assert epoch != "rebase-pr-17"
            raw["mergeable"] = "CONFLICTING"
            selected = survey_mod.survey(cfg, gh, None, counters, deep=False).rebaseable.actionable[0]
            assert selected.attempts == 0 and selected.rebase_budget_key == epoch
            for _ in range(3):
                counters.incr(epoch)
            spent = survey_mod.survey(cfg, gh, None, counters, deep=False).rebaseable.actionable[0]
            assert spent.attempts == 3 and spent.final_resolution  # an owned conflicting PR is closed
            # A new commit alone and a hold both leave that cap in place.
            raw["headRefOid"] = "b" * 40
            raw["statusCheckRollup"][0]["state"] = "FAILURE"
            spent = survey_mod.survey(cfg, gh, None, counters, deep=False).rebaseable.actionable[0]
            assert spent.attempts == 3 and spent.final_resolution
            raw["mergeable"] = "MERGEABLE"
            raw["statusCheckRollup"][0]["state"] = "SUCCESS"
            raw["labels"] = [{"name": "hold"}]
            survey_mod.survey(cfg, gh, None, counters, deep=False)
            assert counters.rebase_budget_key(17) == epoch
            # A live reconciliation request also blocks renewal on green CI.
            raw["labels"] = [{"name": "needs-rebase"}]
            assert survey_mod.survey(cfg, gh, None, counters, deep=False).rebaseable.suppressed[0].attempts == 3
            raw["labels"] = []
            survey_mod.survey(cfg, gh, None, counters, deep=False)
            raw["mergeable"] = "CONFLICTING"
            selected = survey_mod.survey(cfg, gh, None, counters, deep=False).rebaseable.actionable[0]
            assert selected.attempts == 0 and selected.rebase_budget_key != epoch
            assert requests.call_count == 1  # no extra GitHub reads for checkpoints


def test_green_push_handoff_cycle_keeps_its_per_pr_bound():
    gh = GitHub()
    raw = pr(18)
    raw["statusCheckRollup"] = [{"context": "build", "state": "SUCCESS", "startedAt": "2026-10-12T00:00:00Z"}]
    with tempfile.TemporaryDirectory() as directory:
        counters = survey_mod.Counters(SimpleNamespace(state=Path(directory)))
        with (
            patch.object(survey_mod, "me", return_value="me"),
            patch.object(gh, "open_prs", return_value=[raw]),
            patch.object(gh, "rebase_requested", return_value=True),
        ):
            cfg = SimpleNamespace(wid="test")
            for i, character in enumerate("abcd"):
                raw["headRefOid"] = character * 40
                raw["labels"] = []
                survey_mod.survey(cfg, gh, None, counters, deep=False)
                raw["labels"] = [{"name": "needs-rebase"}]
                sv = survey_mod.survey(cfg, gh, None, counters, deep=False)
                if i < 3:
                    selected = sv.rebaseable.actionable[0]
                    assert selected.rebase_budget_key == "rebase-pr-18" and selected.attempts == i
                    counters.incr(selected.rebase_budget_key)
                else:
                    assert not sv.rebaseable.actionable
                    assert sv.rebaseable.suppressed[0].attempts == 3
            # A comment read failure does not permit checkpoint renewal while
            # the label remains, even on another successful head.
            before = counters.rebase_budget_key(18)
            raw["headRefOid"] = "e" * 40
            with patch.object(gh, "rebase_requested", return_value=False):
                sv = survey_mod.survey(cfg, gh, None, counters, deep=False)
            assert not sv.rebaseable.actionable and counters.rebase_budget_key(18) == before


def test_broken_retry_evidence_suppresses_rebase():
    gh = GitHub()
    raw = pr(19, labels=(), conflicting=True)
    with tempfile.TemporaryDirectory() as directory:
        state = Path(directory)
        counters = survey_mod.Counters(SimpleNamespace(state=state))
        (state / "rebase-progress-19.json").write_text("{")
        with patch.object(survey_mod, "me", return_value="me"), patch.object(gh, "open_prs", return_value=[raw]):
            sv = survey_mod.survey(SimpleNamespace(wid="test"), gh, None, counters, deep=False)
        assert not sv.rebaseable.actionable
        assert "checkpoint is unreadable" in sv.rebaseable.suppressed[0].reason
        (state / "rebase-progress-19.json").unlink()
        (state / "rebase-pr-19").write_text("")
        with patch.object(survey_mod, "me", return_value="me"), patch.object(gh, "open_prs", return_value=[raw]):
            sv = survey_mod.survey(SimpleNamespace(wid="test"), gh, None, counters, deep=False)
        assert not sv.rebaseable.actionable
        assert "counter is malformed" in sv.rebaseable.suppressed[0].reason


def test_launch_rechecks_head_hold_and_active_marker():
    from tauceti_worker.work_units import _still_actionable

    gh = GitHub()
    live = {
        "headRefOid": HEAD,
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": "main",
        "mergeable": "MERGEABLE",
        "labels": [{"name": "needs-rebase"}],
    }
    candidate = SimpleNamespace(pr=1, head=HEAD)
    with (
        patch.object(gh, "pr_view", return_value=live),
        patch.object(gh, "rebase_requested", return_value=True) as marker,
        patch("tauceti_worker.state_repair.repair_selected") as repair,
    ):
        assert _still_actionable("rebase", SimpleNamespace(gh=gh), None, candidate)
        live["labels"] = [{"name": "hold"}]
        assert not _still_actionable("rebase", SimpleNamespace(gh=gh), None, candidate)
        live["labels"] = [{"name": "needs-rebase"}]
        live["headRefOid"] = "b" * 40
        assert not _still_actionable("rebase", SimpleNamespace(gh=gh), None, candidate)
        live["headRefOid"] = HEAD
        marker.return_value = False
        assert not _still_actionable("rebase", SimpleNamespace(gh=gh), None, candidate)
        live["mergeable"] = "CONFLICTING"
        assert _still_actionable("rebase", SimpleNamespace(gh=gh), None, candidate)
        assert repair.call_count == 1 and repair.call_args.args[2] == "b" * 40


def test_semantic_evidence_reaches_claimed_repair(provisional=False):
    from tauceti_worker import work_units

    gh = GitHub()
    body = request(author="tau-ceti-bors[bot]")["body"] + (
        "\nTested main: `" + "b" * 40 + "`.\n`TauCeti/Consumer.lean` imports missing `TauCeti.Removed`."
    )
    if provisional:
        body = request(author="tau-ceti-bors[bot]")["body"] + (
            "\nChecker policy: `provisional-diagnostic-v1`. PROVISIONAL SUSPECT, not a proven individual failure."
            "\nCandidate 42, failed commit " + "c" * 40 + ", run attempt 2. Evidence main `" + "b" * 40 + "`."
            "\nDiagnostic path: TauCeti/Consumer.lean. An interaction may be responsible."
        )
    raw = pr(20)
    raw["statusCheckRollup"] = [{"context": "build", "state": "SUCCESS"}]
    w = SimpleNamespace(
        cfg=SimpleNamespace(state=Path(tempfile.gettempdir()) / "rebase-handoff-test"),
        gh=gh,
        claims=SimpleNamespace(begin_branch_work=lambda *args: True),
        rs=SimpleNamespace(bust=lambda *args: None),
    )
    with (
        patch.object(survey_mod, "me", return_value="me"),
        patch.object(gh, "open_prs", return_value=[raw]),
        patch.object(gh, "issue_comments", return_value=[{"user": {"login": "tau-ceti-bors[bot]"}, "body": body}]),
        patch.object(gh, "pr_progress_state", return_value=None),
        patch.object(gh, "pr_view", return_value={**raw, "state": "OPEN", "isDraft": False}),
    ):
        sv = survey_mod.survey(SimpleNamespace(wid="test"), gh, None, SimpleNamespace(read=lambda name: 0), deep=False)
        candidate = sv.rebaseable.actionable[0]
        assert candidate.pr == 20
        with (
            patch.object(work_units, "run_in_bubble", return_value=0) as agent,
            patch.object(work_units, "me", return_value="me"),
        ):
            assert (
                work_units._do_fixlike(
                    w, sv, candidate, SimpleNamespace(agent_name="Codex"), True, prompt_file="rebase.md", label="rebase"
                )
                == 0
            )
        prompt = agent.call_args.args[2]
        assert body in prompt and HEAD in prompt
        assert "Nobody reads your final transcript" in prompt
        assert "You may close this PR" in prompt
        assert "gh pr close 20 --repo TauCetiProject/TauCeti" in prompt
        assert "tauceti-blocked" not in prompt
        assert "Resolve review disagreements" in prompt
        if provisional:
            assert "attribution **unconfirmed**" in prompt
            assert "still complete all verification below" in prompt
            assert "Never integrate another PR's branch" in prompt
        assert "semantic repair may still be needed" in prompt
        assert '"__BIN__' not in prompt
        assert agent.call_args.kwargs["allow_push"] == "me/TauCeti"
        with (
            patch.object(work_units, "run_in_bubble", return_value=0) as other,
            patch.object(sv, "me_login", "different-account"),
        ):
            work_units._do_fixlike(
                w,
                sv,
                candidate,
                SimpleNamespace(agent_name="Codex"),
                True,
                prompt_file="rebase.md",
                label="rebase",
            )
        assert "You may NOT close this PR" in other.call_args.args[2]
    # A lost branch claim starts no authoring task.
    w.claims.begin_branch_work = lambda *args: False
    with patch.object(work_units, "run_in_bubble") as agent:
        assert (
            work_units._do_fixlike(
                w, sv, candidate, SimpleNamespace(agent_name="Codex"), True, prompt_file="rebase.md", label="rebase"
            )
            is None
        )
        agent.assert_not_called()


def test_conflict_round_settles_open_review_findings():
    """A conflict on our own PR whose head Fix would repair gets the findings in the same round."""
    from tauceti_worker import work_units

    gh = GitHub()
    w = SimpleNamespace(
        cfg=SimpleNamespace(state=Path(tempfile.gettempdir()) / "rebase-handoff-test"),
        gh=gh,
        claims=SimpleNamespace(begin_branch_work=lambda *args: True),
        rs=SimpleNamespace(bust=lambda *args: None),
    )
    only = "\nOnly resolve the current Git conflict. Ignore obsolete clean-merge import requests.\n"
    heading = "## Review findings still open at this head"
    finding = survey_mod.Candidate(21, HEAD, "blocking review at head", attempts=0, budget=3)
    bors = {"user": {"login": "tau-ceti-bors[bot]"}, "body": request(author="tau-ceti-bors[bot]")["body"]}

    def prompt(*findings, labels=(), comments=(), account="me", conflicting=True):
        raw = pr(21, labels=labels, conflicting=conflicting)
        with (
            patch.object(survey_mod, "me", return_value="me"),
            patch.object(work_units, "me", return_value="me"),
            patch.object(gh, "open_prs", return_value=[raw]),
            patch.object(gh, "issue_comments", return_value=list(comments)),
            patch.object(gh, "pr_progress_state", return_value=None),
            patch.object(gh, "pr_view", return_value={**raw, "state": "OPEN", "isDraft": False, "baseRefName": "main"}),
            patch.object(work_units, "roadmap_snapshot", return_value=None),
            patch.object(work_units, "run_in_bubble", return_value=0) as agent,
        ):
            sv = survey_mod.survey(
                SimpleNamespace(wid="test"), gh, None, SimpleNamespace(read=lambda name: 0), deep=False
            )
            (candidate,) = sv.rebaseable.actionable
            # Dispatch's fresh check of the selected head is what marks a conflict as live.
            assert work_units._still_actionable("rebase", SimpleNamespace(gh=gh), sv, candidate)
            assert candidate.live_conflict is conflicting
            sv.needs_fix.actionable.extend(findings)
            sv.me_login = account
            work_units._do_fixlike(
                w, sv, candidate, SimpleNamespace(agent_name="Codex"), True, prompt_file="rebase.md", label="rebase"
            )
        return agent.call_args.args[2]

    plain = prompt()
    before, after = plain.split(only)
    assert heading not in plain
    both = prompt(finding)
    assert both.startswith(before + only) and both.endswith(after)
    added = both[len(before + only) : len(both) - len(after)]
    assert added.startswith("\n" + heading), added
    assert "gh pr view 21 --repo TauCetiProject/TauCeti --json comments" in added
    assert '"/repos/TauCetiProject/TauCeti/pulls/21/comments?per_page=100"' in added
    assert "after resolving the conflict, settle those findings in the same push" in added
    assert "does not hold back the conflict resolution" in added
    assert "__" not in added
    # A review of another head, spent fix attempts and an unconfirmed finding add nothing.
    assert prompt(replace(finding, head="b" * 40)) == plain
    assert prompt(replace(finding, attempts=3)) == plain
    assert prompt(replace(finding, partial_history=True)) == plain
    # Another author's PR, a request for this head and a handoff without a conflict keep their scope.
    other = prompt(finding, account="different-account")
    assert only in other and "You may NOT close this PR" in other and heading not in other
    requested = prompt(finding, labels=("needs-rebase",), comments=[bors])
    assert only in requested and bors["body"] in requested and heading not in requested
    handoff = prompt(finding, labels=("needs-rebase",), comments=[bors], conflicting=False)
    assert only not in handoff and bors["body"] in handoff and heading not in handoff
    # A request too long for the prompt is still a request: its text is left out and its scope is
    # kept, with the handoff label and without it.
    oversized = {**bors, "body": bors["body"] + "\n" + "x" * 32768}
    for labels in (("needs-rebase",), ()):
        omitted = prompt(finding, labels=labels, comments=[oversized])
        assert only in omitted and heading not in omitted, labels
        assert "Authenticated recovery request for this head" not in omitted, labels
        assert omitted == prompt(labels=labels, comments=[oversized]), labels
    # So is an import request that the conflict made obsolete, whose text the round clears. (Last:
    # the GitHub object remembers it. Worker CI may pin a Tools revision before that route exists,
    # as in tests/import_repair.py.)
    from tauceti_tools import survey_facts

    imported = {
        "user": {"login": "tauceti-review-bot[bot]"},
        "body": f"Merge-queue recovery for head `{HEAD[:7]}`: stale import after a clean merge.\n"
        f"<!--tauceti-import-repair:v1 {HEAD}-->\n<!--tauceti-import-base:v1 {'b' * 40}-->",
    }

    def recognized(rows):
        return HEAD if rows and rows[-1]["body"] == imported["body"] else None

    known = getattr(survey_facts, "latest_import_request", recognized)
    with patch.object(survey_facts, "latest_import_request", known, create=True):
        obsolete = prompt(finding, comments=[imported])
    assert only in obsolete and imported["body"] not in obsolete and heading not in obsolete


def test_unknown_mergeability_with_merge_conflict_label():
    """UNKNOWN mergeability with `merge-conflict` queues rebase; dispatch still confirms live state."""
    from tauceti_worker import work_units

    def with_mergeable(number, mergeable, labels=()):
        row = pr(number, labels=labels)
        row["mergeable"] = mergeable
        return row

    raw = [
        with_mergeable(31, "UNKNOWN", ("merge-conflict",)),
        with_mergeable(32, "UNKNOWN", ("merge-conflict", "hold")),
        with_mergeable(33, "UNKNOWN", ()),
        with_mergeable(34, "MERGEABLE", ("merge-conflict",)),
        {
            **with_mergeable(35, "UNKNOWN", ("merge-conflict",)),
            "author": {"login": "tauceti-review-bot", "is_bot": True},
            "headRefName": survey_mod.BUMP_HEAD_PREFIX + "test",
            "headRepositoryOwner": {"login": "TauCetiProject"},
            "headRepository": {"name": "TauCeti"},
        },
    ]
    gh = GitHub()
    counters = SimpleNamespace(read=lambda _: 0)
    with (
        patch.object(survey_mod, "me", return_value="me"),
        patch.object(survey_mod, "can_push", return_value=True),
        patch.object(gh, "open_prs", return_value=raw),
    ):
        sv = survey_mod.survey(SimpleNamespace(wid="test"), gh, None, counters, deep=False)
    assert [c.pr for c in sv.rebaseable.actionable] == [31, 35]
    assert sv.rebaseable.actionable[0].reason == "conflicting"
    assert sv.rebaseable.actionable[1].reason == "dependency bump reconciliation"

    w = SimpleNamespace(cfg=SimpleNamespace(state=Path(tempfile.gettempdir())), gh=gh)
    for live_mergeable, expected in (("CONFLICTING", True), ("MERGEABLE", False), ("UNKNOWN", False)):
        live = {**raw[0], "state": "OPEN", "isDraft": False, "baseRefName": "main", "mergeable": live_mergeable}
        with patch.object(gh, "pr_view", return_value=live):
            cand = replace(sv.rebaseable.actionable[0])
            assert work_units._still_actionable("rebase", w, sv, cand) is expected
            assert cand.live_conflict is expected


def test_dual_label_unknown_preserves_handoff_lifetime_budget():
    """UNKNOWN + merge-conflict + needs-rebase keeps the handoff's fixed lifetime budget."""
    from tauceti_worker import work_units

    gh = GitHub()
    bors_comment = {**request(), "user": {"login": request()["author"]}}
    with tempfile.TemporaryDirectory() as directory:
        counters = survey_mod.Counters(SimpleNamespace(state=Path(directory)))
        cfg = SimpleNamespace(wid="test", state=Path(directory))
        # Seed a verified-progress checkpoint so rebase_budget_key(36) returns an epoch key.
        healthy = pr(36, labels=())
        healthy["statusCheckRollup"] = [{"context": "build", "state": "SUCCESS", "startedAt": "2026-10-12T00:00:00Z"}]
        with patch.object(survey_mod, "me", return_value="me"), patch.object(gh, "open_prs", return_value=[healthy]):
            survey_mod.survey(cfg, gh, None, counters, deep=False)
        epoch = counters.rebase_budget_key(36)
        assert epoch != "rebase-pr-36"

        dual = pr(36, labels=("merge-conflict", "needs-rebase"))
        dual["mergeable"] = "UNKNOWN"
        live_mergeable = {**dual, "state": "OPEN", "isDraft": False, "baseRefName": "main", "mergeable": "MERGEABLE"}

        # Case 1: lifetime spent (3), epoch fresh (0) -> handoff must be suppressed, not launched.
        counters.write("rebase-pr-36", survey_mod.MAX_REBASE_ATTEMPTS)
        counters.write(epoch, 0)
        with (
            patch.object(survey_mod, "me", return_value="me"),
            patch.object(gh, "open_prs", return_value=[dual]),
            patch.object(gh, "issue_comments", return_value=[bors_comment]),
        ):
            sv = survey_mod.survey(cfg, gh, None, counters, deep=False)
        assert not sv.rebaseable.actionable
        assert len(sv.rebaseable.suppressed) == 1
        assert sv.rebaseable.suppressed[0].rebase_budget_key == "rebase-pr-36"
        assert not sv.rebaseable.suppressed[0].final_resolution

        # Case 2: lifetime fresh (0), epoch spent (3) -> eligible handoff runs and uses rebase-pr-36.
        counters.write("rebase-pr-36", 0)
        counters.write(epoch, survey_mod.MAX_REBASE_ATTEMPTS)
        with (
            patch.object(survey_mod, "me", return_value="me"),
            patch.object(gh, "open_prs", return_value=[dual]),
            patch.object(gh, "issue_comments", return_value=[bors_comment]),
            patch.object(gh, "pr_view", return_value=live_mergeable),
        ):
            sv = survey_mod.survey(cfg, gh, None, counters, deep=False)
            assert len(sv.rebaseable.actionable) == 1
            cand = sv.rebaseable.actionable[0]
            assert cand.rebase_budget_key == "rebase-pr-36"
            assert cand.reason == "authenticated request for integration repair"
            assert not cand.final_resolution
            w = SimpleNamespace(cfg=cfg, gh=gh)
            assert work_units._still_actionable("rebase", w, sv, replace(cand)) is True


if __name__ == "__main__":
    test_launch_rechecks_head_hold_and_active_marker()
    test_semantic_evidence_reaches_claimed_repair()
    test_semantic_evidence_reaches_claimed_repair(provisional=True)
    test_trusted_paginated_comments()
    test_survey_ownership_head_pause_and_budget()
    test_verified_progress_restores_budget_without_unbounded_retries()
    test_green_push_handoff_cycle_keeps_its_per_pr_bound()
    test_broken_retry_evidence_suppresses_rebase()
    test_conflict_round_settles_open_review_findings()
    test_unknown_mergeability_with_merge_conflict_label()
    test_dual_label_unknown_preserves_handoff_lifetime_budget()
    print("PASS: trusted fork handoff, ownership, stale heads, pause labels and retry cap")
