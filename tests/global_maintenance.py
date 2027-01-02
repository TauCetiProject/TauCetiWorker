"""Global maintenance precedes roadmap choice without expanding GitHub reads."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import importlib
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tauceti_worker.config import ClaimCollision, GitHubUnavailable, NoProgress
from tauceti_worker.github_state import SurveyRows
from tauceti_worker.review_runtime import ReviewRuntime
from tauceti_worker.review_state import ReviewState
from tauceti_worker.survey import PRInfo
from tauceti_worker.work_units import RoundOpts, run_round

work = importlib.import_module("tauceti_worker.work_units")
HEAD = "a" * 40
# PR CI's `build` description for a failed build (TauCetiTools pr-build.yml): a verdict on the head.
VERDICT = "sandboxed build, audit, or simp-NF lint failed"
branch_claimed_elsewhere = work._branch_claimed_elsewhere


def row(number, area, *, author="science", blocking=True, complete=True, contest=None, mergeable="MERGEABLE"):
    return {
        "pr": {
            "number": number,
            "author": {"login": author},
            "headRefOid": HEAD,
            "headRefName": "roadmap/work",
            "headRepositoryOwner": {"login": author},
            "headRepository": {"name": "TauCeti"},
            "labels": [{"name": "roadmap/" + area}],
            "mergeable": mergeable,
            "statusCheckRollup": [{"context": "build", "state": "SUCCESS"}],
        },
        "review": {
            "meta": {
                "head_sha": HEAD,
                "runs": [{"verdict": "request_changes"}],
                "states": {"reuse": "blocking_request"},
            }
            if blocking
            else None,
            "markers": [],
            "rebase_heads": [],
            "contest": contest,
            "issue_complete": complete,
            "review_complete": complete,
        },
    }


class GlobalMaintenance(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # Records here carry fixed timestamps while their files keep real mtimes, so the occasional
        # stale-record sweep would delete the record just written.
        sweeps = patch("tauceti_worker.peer_claims.random.random", return_value=1.0)
        sweeps.start()
        self.addCleanup(sweeps.stop)
        root = Path(self.tmp.name)
        cfg = SimpleNamespace(
            wid="test",
            sbcache=root / "sb",
            store_dir=root / "review",
            state=root,
            home=root / "home",
            quota_cache=root / "quota",
        )

        def forbidden(*args, **kwargs):
            self.fail("global discovery performed an upstream or per-PR history read")

        gh = SimpleNamespace(
            repo="org/repo",
            open_prs=forbidden,
            issue_comments=forbidden,
            review_comments=forbidden,
            fresh_claim_age=forbidden,
            rebase_requested=forbidden,
        )
        self.counter_values = {}
        self.merged_heads = {}  # the head each PR's last fix-ci attempt pushed after merging main
        self.merged_base = "main"  # the base branch those attempts merged
        self.declined = []  # (pr, head) found to fail differently from the repaired failure
        self.w = SimpleNamespace(
            cfg=cfg,
            gh=gh,
            claims=SimpleNamespace(),
            rs=ReviewState(cfg, gh),
            counters=SimpleNamespace(
                read=lambda key: self.counter_values.get(key, 0),
                write=lambda k, v: self.counter_values.update({k: v}),
                ci_main_merge_head=lambda pr: self.merged_heads.get(pr, ""),
                ci_main_merge_failure=lambda pr: VERDICT if self.merged_heads.get(pr) else "",
                ci_main_merge_base=lambda pr: self.merged_base if self.merged_heads.get(pr) else "",
                decline_ci_main_merge=lambda pr, head: self.declined.append((pr, head)),
            ),
        )
        self.opts = RoundOpts(
            only=["rebase", "fix-ci", "fix", "review", "roadmap"],
            agent="claude",
            work_model="claude-opus-5-5",
            sandbox_host=True,
            dry_run=False,
        )
        for item in (
            patch.dict(os.environ, {"TAUCETI_GITHUB_STATE_URL": "https://state.test", "TAUCETI_ROADMAP_SKIP": ""}),
            patch.object(work, "roadmap_only", return_value=None),
            # The roadmap repository defines no umbrella (tests/roadmap_umbrella.py covers them).
            patch("tauceti_worker.umbrellas.read_umbrella", return_value=None),
            # Every pinned area here exists (tests/roadmap_umbrella.py covers --roadmap-only validation).
            patch.object(work, "unknown_roadmap", return_value=None),
            patch("tauceti_worker.survey.me", return_value="science"),
            patch.object(work, "mirror_creds"),
            patch.object(work, "_branch_claimed_elsewhere", return_value=False),
            patch.object(work, "spread_candidates", side_effect=lambda cs: sorted(cs, key=lambda c: c.pr)),
            patch.object(work, "age_spread", side_effect=lambda cs: sorted(cs, key=lambda c: c.pr)),
        ):
            item.start()
            self.addCleanup(item.stop)

    def run_round(self, rows, dispatch=None, *, author_count=3):
        self.calls = []

        def perform(stage, _w, sv, candidate, _opts):
            self.calls.append((stage, candidate.pr, candidate.reason, sv.roadmap_only))
            return dispatch(stage, candidate) if dispatch else 0

        with (
            patch(
                "tauceti_worker.github_state.read_survey",
                return_value=(True, SurveyRows(rows, {"science": author_count})),
            ) as query,
            patch.object(work, "dispatch", side_effect=perform),
            patch.object(work, "roadmap_areas", return_value=["NewArea"]) as areas,
            patch.object(work, "roadmap_core_areas", return_value=frozenset()),
        ):
            result = run_round(self.w, self.opts)
        return result, query, areas

    def test_a_peer_claim_found_once_is_skipped_by_every_worker_before_fresh_reads(self):
        shared = tempfile.TemporaryDirectory()
        self.addCleanup(shared.cleanup)
        self.w.claims.collisions = 0

        def collide(stage, candidate):
            if candidate.pr == 10:
                self.w.claims.collisions += 1  # dispatch read the PR, then lost the lease
                return None
            return 0

        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=shared.name):
            self.run_round([row(10, "Other"), row(20, "Other")], collide)
            self.assertEqual([(s, n) for s, n, *_ in self.calls], [("fix", 10), ("fix", 20)])
            # The next round on any worker skips #10 without dispatching (no fresh PR reads).
            self.run_round([row(10, "Other"), row(20, "Other")], collide)
            self.assertEqual([(s, n) for s, n, *_ in self.calls], [("fix", 20)])
        # Without the configured shared directory nothing is recorded or skipped.
        self.run_round([row(10, "Other"), row(20, "Other")], collide)
        self.assertEqual([(s, n) for s, n, *_ in self.calls], [("fix", 10), ("fix", 20)])

    def test_an_unavailable_review_source_selects_other_work_and_spares_peers(self):
        from tauceti_worker.config import ReviewSourceUnavailable

        shared = tempfile.TemporaryDirectory()
        self.addCleanup(shared.cleanup)
        self.w.claims.collisions = 0

        def unavailable(stage, candidate):
            if candidate.pr == 10:
                raise ReviewSourceUnavailable("review #10: source preparation unavailable before inference")
            return 0

        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=shared.name):
            result, *_ = self.run_round([row(10, "Other"), row(20, "Other")], unavailable)
            self.assertEqual(result, 0)
            self.assertEqual([(s, n) for s, n, *_ in self.calls], [("fix", 10), ("fix", 20)])
            # Any worker on the host now skips #10 at this head without dispatching it.
            self.run_round([row(10, "Other"), row(20, "Other")], unavailable)
            self.assertEqual([(s, n) for s, n, *_ in self.calls], [("fix", 20)])

    def test_repeated_unavailable_sources_in_one_round_back_off(self):
        from tauceti_worker.config import ReviewSourceUnavailable

        def unavailable(stage, candidate):
            raise ReviewSourceUnavailable(f"review #{candidate.pr}: source preparation unavailable")

        rows = [row(n, "Other") for n in (10, 20, 30, 40)]
        with self.assertRaises(ReviewSourceUnavailable):
            self.run_round(rows, unavailable)
        self.assertEqual([n for _, n, *_ in self.calls], [10, 20, 30])

    def test_the_unavailable_source_cutoff_spans_prepared_tier_rounds(self):
        import dataclasses

        from tauceti_worker.config import ReviewSourceUnavailable
        from tauceti_worker.survey import Candidate, Survey

        def tier(numbers):
            prepared = Survey(worker_id="test", roadmap_only="auto")
            prepared._round_scope = (True, False)
            prepared.needs_fix.actionable = [Candidate(n, HEAD) for n in numbers]
            return prepared

        def unavailable(stage, _w, _sv, candidate, _opts):
            raise ReviewSourceUnavailable(f"review #{candidate.pr}: source preparation unavailable")

        self.opts.only = ["fix"]
        with patch.object(work, "dispatch", side_effect=unavailable):
            first = dataclasses.replace(self.opts)
            with self.assertRaises(ClaimCollision):
                run_round(self.w, first, prepared_survey=tier([10, 20]))
            second = dataclasses.replace(self.opts)
            with self.assertRaises(ReviewSourceUnavailable):
                run_round(self.w, second, prepared_survey=tier([30, 40]))
        self.assertEqual([n for _, n in self.opts.unavailable_sources], [10, 20, 30])

    def test_the_unfocused_fallback_keeps_the_rounds_unavailable_source_count(self):
        from tauceti_worker.config import ReviewSourceUnavailable

        def unavailable(stage, _w, _sv, candidate, _opts):
            raise ReviewSourceUnavailable(f"review #{candidate.pr}: source preparation unavailable")

        self.opts.unavailable_sources[:] = [("review", 1), ("review", 2)]
        with (
            patch(
                "tauceti_worker.github_state.read_survey",
                return_value=(True, SurveyRows([row(10, "Other"), row(20, "Other")], {"science": 3})),
            ),
            patch.object(work, "dispatch", side_effect=unavailable),
            patch.object(work, "roadmap_areas", return_value=["NewArea"]),
            patch.object(work, "roadmap_core_areas", return_value=frozenset()),
        ):
            with self.assertRaises(ReviewSourceUnavailable):
                run_round(self.w, self.opts, use_fleet_focus=False)
        self.assertEqual([n for _, n in self.opts.unavailable_sources], [1, 2, 10])

    def test_unavailable_source_hints_are_short_and_separate_from_claims(self):
        from tauceti_worker import peer_claims

        shared = tempfile.TemporaryDirectory()
        self.addCleanup(shared.cleanup)
        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=shared.name):
            peer_claims.note("forgejo:one/project", "review", 7, HEAD, now=1000, unavailable=True)
            self.assertTrue(peer_claims.hinted("forgejo:one/project", "review", 7, HEAD, now=1001, unavailable=True))
            self.assertFalse(peer_claims.hinted("forgejo:one/project", "review", 7, HEAD, now=1001))
            self.assertFalse(
                peer_claims.hinted("forgejo:one/project", "review", 7, "b" * 40, now=1001, unavailable=True)
            )
            self.assertFalse(peer_claims.hinted("forgejo:one/project", "fix", 7, HEAD, now=1001, unavailable=True))
            self.assertFalse(peer_claims.hinted("forgejo:one/project", "review", 7, HEAD, now=1301, unavailable=True))

    def test_diff_guard_records_are_per_head_and_outlast_claim_hints(self):
        from tauceti_worker import peer_claims

        shared = tempfile.TemporaryDirectory()
        self.addCleanup(shared.cleanup)
        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=shared.name):
            self.assertFalse(peer_claims.diff_guarded("forgejo:one/project", 7, HEAD, now=1000))
            peer_claims.note_diff_guard("forgejo:one/project", 7, HEAD, now=1000)
            self.assertTrue(peer_claims.diff_guarded("forgejo:one/project", 7, HEAD, now=1000 + 3600))
            self.assertFalse(peer_claims.diff_guarded("forgejo:one/project", 7, "b" * 40, now=1001), "a push")
            self.assertFalse(peer_claims.diff_guarded("github:one/project", 7, HEAD, now=1001))
            self.assertFalse(peer_claims.hinted("forgejo:one/project", "review", 7, HEAD, now=1001))
            self.assertFalse(
                peer_claims.diff_guarded("forgejo:one/project", 7, HEAD, now=1000 + peer_claims.GUARD_TTL_S + 1)
            )
        self.assertFalse(peer_claims.diff_guarded("forgejo:one/project", 7, HEAD), "no shared directory")

    def test_a_diff_guarded_review_head_is_skipped_as_no_work(self):
        from tauceti_worker import peer_claims
        from tauceti_worker.survey import Candidate, Survey

        prepared = Survey(worker_id="test", roadmap_only="auto")
        prepared._round_scope = (True, False)
        prepared.reviewable.actionable = [Candidate(10, HEAD)]
        self.opts.only = ["review"]
        with (
            patch.object(peer_claims, "diff_guarded", return_value=True) as guarded,
            patch.object(work, "dispatch") as dispatch,
        ):
            with self.assertRaises(work.NoEligibleWork):
                run_round(self.w, self.opts, prepared_survey=prepared)
        guarded.assert_called_once()
        self.assertEqual(guarded.call_args.args[1:], (10, HEAD))
        dispatch.assert_not_called()
        # A green build at the same head lifts the engine's guards: the review is offered again.
        prepared.open_prs = [
            PRInfo(10, HEAD, "roadmap/work", "science", "TauCeti", False, "MERGEABLE", "science", True, False)
        ]
        prepared.reviewable.actionable = [Candidate(10, HEAD)]
        with (
            patch.object(peer_claims, "diff_guarded", return_value=True),
            patch.object(work, "dispatch", return_value=0) as dispatch,
        ):
            run_round(self.w, self.opts, prepared_survey=prepared)
        dispatch.assert_called_once()

    def test_unchanged_review_records_are_per_head_scope_and_expire(self):
        from tauceti_worker import peer_claims

        shared = tempfile.TemporaryDirectory()
        self.addCleanup(shared.cleanup)
        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=shared.name):
            self.assertFalse(peer_claims.unchanged_review_noted("github:one/project", 7, HEAD, now=1000))
            peer_claims.note_unchanged_review("github:one/project", 7, HEAD, now=1000)
            self.assertTrue(peer_claims.unchanged_review_noted("github:one/project", 7, HEAD, now=1000 + 3600))
            self.assertFalse(peer_claims.unchanged_review_noted("github:one/project", 7, "b" * 40, now=1001), "a push")
            self.assertFalse(peer_claims.unchanged_review_noted("forgejo:one/project", 7, HEAD, now=1001))
            self.assertFalse(peer_claims.diff_guarded("github:one/project", 7, HEAD, now=1001))
            self.assertFalse(
                peer_claims.unchanged_review_noted(
                    "github:one/project", 7, HEAD, now=1000 + peer_claims.UNCHANGED_REVIEW_TTL_S + 1
                )
            )
        self.assertFalse(peer_claims.unchanged_review_noted("github:one/project", 7, HEAD), "no shared directory")

    def test_a_review_head_found_unchanged_by_a_peer_is_skipped_as_no_work(self):
        from tauceti_worker import peer_claims
        from tauceti_worker.survey import Candidate, Survey

        prepared = Survey(worker_id="test", roadmap_only="auto")
        prepared._round_scope = (True, False)
        prepared.reviewable.actionable = [Candidate(10, HEAD, partial_history=True)]
        self.opts.only = ["review"]
        with (
            patch.object(peer_claims, "unchanged_review_noted", return_value=True) as noted,
            patch.object(work, "dispatch") as dispatch,
        ):
            with self.assertRaises(work.NoEligibleWork):
                run_round(self.w, self.opts, prepared_survey=prepared)
        self.assertEqual(noted.call_args.args[1:], (10, HEAD))
        dispatch.assert_not_called()
        # So is a candidate from complete history that this worker's own ledger has not seen reviewed.
        prepared.reviewable.actionable = [Candidate(10, HEAD)]
        with (
            patch.object(peer_claims, "unchanged_review_noted", return_value=True),
            patch.object(work, "dispatch") as dispatch,
        ):
            with self.assertRaises(work.NoEligibleWork):
                run_round(self.w, self.opts, prepared_survey=prepared)
        dispatch.assert_not_called()
        # A new contest reply at the same head is offered.
        prepared.reviewable.actionable = [Candidate(10, HEAD, contest="reuse", contest_reply_id=999)]
        with (
            patch.object(peer_claims, "unchanged_review_noted", return_value=True),
            patch.object(work, "dispatch", return_value=0) as dispatch,
        ):
            run_round(self.w, self.opts, prepared_survey=prepared)
        dispatch.assert_called_once()

    def test_fixed_heads_are_recorded_per_pr_and_scope_and_expire(self):
        from tauceti_worker import peer_claims

        shared = tempfile.TemporaryDirectory()
        self.addCleanup(shared.cleanup)
        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=shared.name):
            self.assertEqual(peer_claims.fixed_heads("forgejo:one/project", 7), set())
            peer_claims.note_fixed_head("forgejo:one/project", 7, HEAD)
            peer_claims.note_fixed_head("forgejo:one/project", 7, HEAD)
            peer_claims.note_fixed_head("forgejo:one/project", 7, "b" * 40)
            self.assertEqual(peer_claims.fixed_heads("forgejo:one/project", 7), {HEAD, "b" * 40})
            self.assertEqual(peer_claims.fixed_heads("forgejo:one/project", 8), set())
            self.assertEqual(peer_claims.fixed_heads("github:one/project", 7), set())
            later = os.path.getmtime(peer_claims._fixed_dir("forgejo:one/project", 7) / HEAD)
            self.assertEqual(
                peer_claims.fixed_heads("forgejo:one/project", 7, now=later + peer_claims.FIXED_HEAD_TTL_S + 1), set()
            )
        self.assertEqual(peer_claims.fixed_heads("forgejo:one/project", 7), set(), "no shared directory")

    def test_the_fix_cap_counts_distinct_heads_per_pr(self):
        from tauceti_worker import peer_claims
        from tauceti_worker.constants import MAX_FIX_ROUNDS_WITHOUT_APPROVAL
        from tauceti_worker.survey import Candidate

        shared = tempfile.TemporaryDirectory()
        self.addCleanup(shared.cleanup)
        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=shared.name):
            scope = work._claim_scope(self.w)
            heads = [f"{n:040x}" for n in range(MAX_FIX_ROUNDS_WITHOUT_APPROVAL + 1)]
            for head in heads[:-1]:
                self.assertFalse(work._fix_cap_reached(self.w, Candidate(10, head)))
                self.assertFalse(work._fix_cap_reached(self.w, Candidate(10, head)), "a retry at one head")
            self.assertEqual(len(peer_claims.fixed_heads(scope, 10)), MAX_FIX_ROUNDS_WITHOUT_APPROVAL)
            self.assertFalse(work._fix_cap_reached(self.w, Candidate(11, heads[-1])), "per PR")
            self.assertFalse(work._fix_cap_spent(self.w, Candidate(10, heads[0])), "a recorded head is not counted")
            self.assertTrue(work._fix_cap_spent(self.w, Candidate(10, heads[-1])))
            self.assertTrue(work._fix_cap_reached(self.w, Candidate(10, heads[-1])))
            self.assertNotIn(heads[-1], peer_claims.fixed_heads(scope, 10), "the capped head is not recorded")

    def test_an_approval_resets_the_fix_cap_once(self):
        from tauceti_worker import peer_claims
        from tauceti_worker.constants import MAX_FIX_ROUNDS_WITHOUT_APPROVAL
        from tauceti_worker.survey import Candidate

        shared = tempfile.TemporaryDirectory()
        self.addCleanup(shared.cleanup)
        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=shared.name):
            scope = work._claim_scope(self.w)
            heads = [f"{n:040x}" for n in range(1, 2 * MAX_FIX_ROUNDS_WITHOUT_APPROVAL + 2)]
            for head in heads[:MAX_FIX_ROUNDS_WITHOUT_APPROVAL]:
                self.assertFalse(work._fix_cap_reached(self.w, Candidate(10, head)))
            approved = "a" * 40
            self.assertTrue(peer_claims.note_approved_head(scope, 10, approved))
            self.assertEqual(peer_claims.fixed_heads(scope, 10), set(), "the approval starts a fresh count")
            after = heads[MAX_FIX_ROUNDS_WITHOUT_APPROVAL : 2 * MAX_FIX_ROUNDS_WITHOUT_APPROVAL]
            for head in after[:2]:
                self.assertFalse(work._fix_cap_reached(self.w, Candidate(10, head)))
            # A survey replaying the same approval from a cached scoreboard keeps the later rounds.
            self.assertFalse(peer_claims.note_approved_head(scope, 10, approved))
            self.assertEqual(peer_claims.fixed_heads(scope, 10), set(after[:2]))
            for head in after[2:]:
                self.assertFalse(work._fix_cap_reached(self.w, Candidate(10, head)))
            self.assertTrue(work._fix_cap_reached(self.w, Candidate(10, heads[-1])), "the cap is reached again")
            self.assertFalse(peer_claims.note_approved_head(scope, 11, ""), "no head, no record")
        self.assertFalse(peer_claims.note_approved_head("forgejo:one/project", 10, approved), "no shared directory")

    def test_an_approval_during_the_claim_cancels_the_fix_cap_closure(self):
        from tauceti_worker import peer_claims
        from tauceti_worker.constants import MAX_FIX_ROUNDS_WITHOUT_APPROVAL

        shared = tempfile.TemporaryDirectory()
        self.addCleanup(shared.cleanup)
        sv, c, _ = self.spent_fixture()
        self.counter_values.clear()
        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=shared.name):
            scope = work._claim_scope(self.w)
            for n in range(MAX_FIX_ROUNDS_WITHOUT_APPROVAL):
                peer_claims.note_fixed_head(scope, 10, f"{n:040x}")

            def claim(*args, **kwargs):
                peer_claims.note_approved_head(scope, 10, "a" * 40)  # a peer records an approval
                return True

            self.w.claims.begin_branch_work = Mock(side_effect=claim)
            with patch.object(work, "gh_run") as mutation:
                self.assertNotEqual(work._close_capped_pr(self.w, sv, c), 0)
            mutation.assert_not_called()

    def test_the_fix_cap_closes_a_maintained_pr(self):
        from tauceti_worker import peer_claims
        from tauceti_worker.constants import MAX_FIX_ROUNDS_WITHOUT_APPROVAL

        shared = tempfile.TemporaryDirectory()
        self.addCleanup(shared.cleanup)
        sv, c, live = self.spent_fixture()
        self.counter_values.clear()  # the per-head attempt budget is not spent

        def close(argv, **kwargs):
            live["state"] = "CLOSED"
            return SimpleNamespace(returncode=0)

        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=shared.name):
            scope = work._claim_scope(self.w)
            for n in range(MAX_FIX_ROUNDS_WITHOUT_APPROVAL):
                peer_claims.note_fixed_head(scope, 10, f"{n:040x}")
            with patch.object(work, "gh_run", side_effect=close) as mutation:
                self.assertEqual(work._close_capped_pr(self.w, sv, c), 0)
            argv = mutation.call_args.args[0]
            self.assertEqual(argv[:4], ["gh", "pr", "close", "10"])
            self.assertEqual(argv[argv.index("--repo") + 1], self.w.gh.repo, "the selected source's repository")
            self.assertIn(f"after {MAX_FIX_ROUNDS_WITHOUT_APPROVAL} fix rounds", argv[argv.index("--comment") + 1])
            self.assertEqual(peer_claims.fixed_heads(scope, 10), set(), "a reopened PR starts a fresh count")
            self.w.claims.release.assert_called_once()

    def test_the_fix_cap_never_closes_another_authors_pr_or_a_kept_one(self):
        from tauceti_worker import peer_claims
        from tauceti_worker.constants import MAX_FIX_ROUNDS_WITHOUT_APPROVAL

        shared = tempfile.TemporaryDirectory()
        self.addCleanup(shared.cleanup)
        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=shared.name):
            scope = work._claim_scope(self.w)
            for n in range(MAX_FIX_ROUNDS_WITHOUT_APPROVAL):
                peer_claims.note_fixed_head(scope, 10, f"{n:040x}")
            for changes in ({"labels": [{"name": "keep"}]}, {"author": {"login": "peer"}}):
                with self.subTest(changes=changes):
                    sv, c, _ = self.spent_fixture(**changes)
                    with patch.object(work, "gh_run") as mutation:
                        self.assertIsNone(work._close_capped_pr(self.w, sv, c))
                    mutation.assert_not_called()
                    self.assertEqual(len(peer_claims.fixed_heads(scope, 10)), MAX_FIX_ROUNDS_WITHOUT_APPROVAL)
            sv, c, _ = self.spent_fixture()
            sv.me_login = "someone-else"  # a contributor's PR that the fleet fixes
            self.w.claims.begin_branch_work = Mock(side_effect=AssertionError("no claim for a foreign PR"))
            with patch.object(work, "gh_run") as mutation:
                self.assertIsNone(work._close_capped_pr(self.w, sv, c))
            mutation.assert_not_called()

    def test_a_foreign_pr_at_the_fix_cap_is_skipped_before_any_read(self):
        from tauceti_worker import peer_claims
        from tauceti_worker.constants import MAX_FIX_ROUNDS_WITHOUT_APPROVAL

        shared = tempfile.TemporaryDirectory()
        self.addCleanup(shared.cleanup)
        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=shared.name):
            scope = work._claim_scope(self.w)
            for n in range(MAX_FIX_ROUNDS_WITHOUT_APPROVAL):
                peer_claims.note_fixed_head(scope, 10, f"{n:040x}")
            # PR 10 stands for a contributor's PR that the fleet fixes but does not maintain.
            with patch.object(work, "owns_pr", side_effect=lambda sv, p, **k: p.number != 10):
                self.run_round([row(10, "Other"), row(20, "Other")])
            self.assertEqual([call[:2] for call in self.calls], [("fix", 20)])
            self.calls.clear()
            self.run_round([row(10, "Other")])
            self.assertEqual([call[:2] for call in self.calls], [("fix", 10)], "a maintained PR goes on to close")

    def test_the_fix_cap_is_counted_only_after_the_live_recheck_confirms_the_fix(self):
        import inspect

        source = inspect.getsource(work.dispatch)
        recheck = source.index("actionable = _still_actionable(stage, w, sv, c, explicit=explicit)")
        cap = source.index("_fix_cap_reached(w, c)")
        self.assertLess(recheck, cap)
        guard = source[source.rindex('stage == "fix"', 0, cap) : cap]
        for condition in ("actionable is True", "not c.partial_history", "c.pr not in bump_prs(sv)"):
            self.assertIn(condition, guard)

    def test_peer_claim_hints_expire_and_are_scoped(self):
        from tauceti_worker import peer_claims

        shared = tempfile.TemporaryDirectory()
        self.addCleanup(shared.cleanup)
        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=shared.name):
            peer_claims.note("forgejo:one/project", "rebase", 7, HEAD, now=1000)
            self.assertTrue(peer_claims.hinted("forgejo:one/project", "fix", 7, "b" * 40, now=1001))
            self.assertFalse(peer_claims.hinted("forgejo:one/project", "review", 7, HEAD, now=1001))
            self.assertFalse(peer_claims.hinted("github:one/project", "rebase", 7, HEAD, now=1001))
            self.assertFalse(peer_claims.hinted("forgejo:one/project", "rebase", 7, HEAD, now=1000 + 601))
            self.assertFalse(peer_claims.hinted("forgejo:one/project", "rebase", 7, HEAD, now=0))

    def test_prepared_source_survey_keeps_global_peer_claim_checks(self):
        from tauceti_worker.survey import Candidate, Survey

        prepared = Survey(worker_id="test", roadmap_only="auto")
        prepared._round_scope = (True, False)
        prepared.needs_fix.actionable = [Candidate(10, HEAD)]
        self.opts.only = ["fix"]
        with (
            patch.object(work, "_branch_claimed_elsewhere", return_value=True) as hint,
            patch.object(work, "dispatch") as dispatch,
        ):
            with self.assertRaises(ClaimCollision):
                run_round(self.w, self.opts, prepared_survey=prepared)
        hint.assert_called_once_with(self.w, 10)
        dispatch.assert_not_called()

    def test_prepared_fleet_focus_falls_back_to_both_sources(self):
        from tauceti_worker.survey import Survey

        prepared = Survey(worker_id="test", roadmap_only="Algebra")
        prepared._round_scope = (False, True)
        prepared.count_account({"forgejo": None})
        self.opts.only = ["roadmap"]
        with (
            patch.dict(os.environ, {"TAUCETI_WORKER_FORGES": "both", "TAUCETI_NEW_PR_FORGE": "github"}),
            patch("tauceti_worker.multi_source.run_round", return_value=0) as global_round,
            patch.object(work, "log") as logged,
        ):
            self.assertEqual(run_round(self.w, self.opts, prepared_survey=prepared), 0)
        self.assertFalse(global_round.call_args.kwargs["use_fleet_focus"])
        logged.assert_any_call("Fleet roadmap focus: open PR count incomplete; selecting global maintenance")

    def test_missing_count_and_claimed_maintenance_preserve_collision(self):
        from tauceti_worker.survey import Candidate, Survey

        prepared = Survey(worker_id="test", roadmap_only="auto")
        prepared._round_scope = (True, False)
        prepared.count_account({"forgejo": None})
        prepared.needs_fix.actionable = [Candidate(10, HEAD)]
        self.opts.only = ["fix", "roadmap"]
        with (
            patch.object(work, "_branch_claimed_elsewhere", return_value=True),
            patch.object(work, "dispatch") as dispatch,
            self.assertRaisesRegex(ClaimCollision, "open PR count is incomplete"),
        ):
            run_round(self.w, self.opts, prepared_survey=prepared)
        dispatch.assert_not_called()

    def test_priority_labelled_reviews_come_before_all_other_pr_work(self):
        from tauceti_worker.config import NoProgress as Declined

        def labelled(item, *names):
            item["pr"]["labels"].extend({"name": name} for name in names)
            return item

        rows = [
            row(10, "Other"),  # our fix
            row(20, "Other", author="peer", blocking=False),  # a first review
            labelled(row(30, "Other", author="peer", blocking=False), "GRH"),  # a priority review
            row(40, "Other", blocking=False, mergeable="CONFLICTING"),  # our conflict rebase
            labelled(row(50, "Other"), "grh"),  # our fix on a priority PR: not raised
        ]
        self.opts.only = ["rebase", "fix", "review"]

        def order(environment):
            with patch.dict(os.environ, environment):
                if not environment:
                    os.environ.pop("TAUCETI_PRIORITY_LABELS", None)
                with self.assertRaises(Declined):
                    self.run_round(rows, lambda stage, candidate: None)
            return [(s, n) for s, n, *_ in self.calls]

        ordinary = order({})
        # Reviews within one tier are drawn in a random order.
        self.assertEqual(ordinary[:3], [("rebase", 40), ("fix", 10), ("fix", 50)])
        self.assertEqual(sorted(ordinary[3:]), [("review", 20), ("review", 30), ("review", 40)])
        # The labelled PR's review leads; its fix, and every other unit, keeps its place.
        prioritized = order({"TAUCETI_PRIORITY_LABELS": "wip, grh"})
        self.assertEqual(prioritized[:4], [("review", 30), ("rebase", 40), ("fix", 10), ("fix", 50)])
        self.assertEqual(sorted(prioritized[4:]), [("review", 20), ("review", 40)])
        # An empty setting is off.
        self.assertEqual(order({"TAUCETI_PRIORITY_LABELS": " "})[:3], ordinary[:3])
        # Hold labels still stop a priority PR's review.
        labelled(rows[2], "on-hold")
        self.assertNotIn(("review", 30), order({"TAUCETI_PRIORITY_LABELS": "grh"}))

    def test_priority_reviews_skip_reviewer_affinity_and_review_throttles(self):
        import time

        from tauceti_worker.survey import Candidate, Survey

        sv = Survey(worker_id="test")
        sv.reviewable.actionable = [
            Candidate(1, HEAD, ready_at=int(time.time()), priority=True),
            Candidate(2, HEAD, ready_at=int(time.time())),
        ]
        # The throttles hold back a fresh, short queue, but never a priority review.
        work.throttle_review(sv, SimpleNamespace(review_min_queue=5, review_min_age=60))
        self.assertEqual([c.pr for c in sv.reviewable.actionable], [1])

        # A peer reviewer's first-refusal window defers an ordinary re-review, never a priority one.
        prepared = Survey(worker_id="test", roadmap_only="auto")
        prepared._round_scope = (True, False)
        recent = int(time.time()) - 60
        prepared.reviewable.actionable = [
            Candidate(1, HEAD, ready_at=recent, preferred_reviewer="peer", rereview=True),
            Candidate(2, HEAD, ready_at=recent, preferred_reviewer="peer", priority=True),
        ]
        self.opts.only = ["review"]
        offered = []

        def perform(stage, _w, _sv, candidate, _opts):
            offered.append(candidate.pr)

        with (
            patch.object(work, "dispatch", side_effect=perform),
            patch.object(work, "review_publisher", return_value="science"),
            self.assertRaises(NoProgress),
        ):
            run_round(self.w, self.opts, prepared_survey=prepared)
        self.assertEqual(offered, [2])

    def test_held_prs_do_not_consume_automatic_maintenance_or_reviews(self):
        for label in ("on-hold", "human", "hold", "keep", "do-not-close"):
            held = row(10, "Other", mergeable="CONFLICTING")
            held["pr"]["labels"].append({"name": label})
            self.run_round([held, row(20, "Other")])
            self.assertEqual([(s, n) for s, n, *_ in self.calls], [("fix", 20)])
            if label in {"keep", "do-not-close"}:
                continue  # These prohibit closure/recovery, not ordinary reviews.
            held = row(10, "Other", author="peer", blocking=False)
            held["pr"]["labels"].append({"name": label})
            self.run_round([held, row(20, "Other")])
            self.assertEqual([(s, n) for s, n, *_ in self.calls], [("fix", 20)])

    def test_current_review_findings_can_be_fixed_without_green_ci(self):
        self.opts.only = ["fix", "review", "roadmap"]
        for state in (None, "PENDING", "FAILURE"):
            with self.subTest(build=state):
                pr = row(10, "Other")
                pr["pr"]["statusCheckRollup"] = [] if state is None else [{"context": "build", "state": state}]
                self.run_round([pr])
                self.assertEqual(self.calls[0][:2], ("fix", 10))
                # Moving the head invalidates these findings even when CI is
                # unavailable; removing the CI prerequisite must not revive them.
                pr["review"]["meta"]["head_sha"] = "b" * 40
                self.run_round([pr])
                self.assertEqual(self.calls[0][:2], ("roadmap", 0))
                # An old awaiting-author label with incomplete history must
                # not substitute for actual findings at the new head.
                pr["pr"]["labels"].append({"name": "awaiting-author"})
                pr["review"]["issue_complete"] = False
                pr["review"]["review_complete"] = False
                self.run_round([pr])
                self.assertEqual(self.calls[0][:2], ("roadmap", 0))
        self.opts.only = ["fix-ci", "fix", "review", "roadmap"]
        pr = row(10, "Other")
        pr["pr"]["statusCheckRollup"] = [{"context": "build", "state": "FAILURE"}]
        self.run_round([pr])
        self.assertEqual(self.calls[0][:2], ("fix-ci", 10))

    def test_old_pause_comments_cannot_strand_maintenance(self):
        for marker, expected in (
            ({"head": HEAD, "author": "science"}, [("fix", 10)]),
            ({"head": "b" * 40, "author": "science"}, [("fix", 10)]),
            ({"head": HEAD, "author": "peer"}, [("fix", 10)]),
        ):
            blocked = row(10, "Other")
            blocked["review"]["blocked"] = [marker]
            self.run_round([blocked, row(20, "Other")])
            self.assertEqual([(s, n) for s, n, *_ in self.calls], expected)

    def test_spent_owned_pr_is_selected_for_final_resolution(self):
        from tauceti_worker.survey import MAX_FIX_ATTEMPTS

        self.counter_values[f"fix-10-{HEAD[:12]}"] = MAX_FIX_ATTEMPTS
        flags = []
        self.run_round([row(10, "Other")], lambda stage, c: flags.append(c.final_resolution) or 0)
        self.assertEqual(self.calls[0][:2], ("fix", 10))
        self.assertEqual(flags, [True])

    def test_old_pause_comment_does_not_bypass_operator_hold(self):
        pr = row(10, "Other")
        pr["pr"]["labels"].append({"name": "hold"})
        pr["review"]["blocked"] = [{"head": HEAD, "author": "science"}]
        self.run_round([pr, row(20, "Other")])
        self.assertEqual(self.calls[0][:2], ("fix", 20))

    def test_last_permitted_fix_attempt_requires_resolution(self):
        from tauceti_worker.survey import MAX_FIX_ATTEMPTS

        self.counter_values[f"fix-10-{HEAD[:12]}"] = MAX_FIX_ATTEMPTS - 1
        flags = []
        self.run_round([row(10, "Other")], lambda stage, c: flags.append(c.final_resolution) or 0)
        self.assertEqual(flags, [True])

    def spent_fixture(self, **changes):
        sv = work.Survey(worker_id="test", me_login="science")
        sv.open_prs = [PRInfo.from_json(row(10, "Other")["pr"])]
        live = dict(state="OPEN", headRefOid=HEAD, isDraft=False, labels=[], author={"login": "science"})
        live.update(changes)
        self.w.gh.pr_view = lambda *_: dict(live)
        self.counter_values[f"fix-10-{HEAD[:12]}"] = 3
        self.w.rs = SimpleNamespace(
            gh_meta=lambda *a, **k: SimpleNamespace(
                data={"head_sha": HEAD, "states": {"reuse": "blocking_request"}}, provenance="fresh"
            ),
            ledger_blocking=lambda *a: True,
            newest_contest_reply=lambda *a, **k: None,
            bust=Mock(),
        )
        self.w.claims = SimpleNamespace(
            begin_branch_work=Mock(return_value=True),
            release=Mock(),
            stop_heartbeat=Mock(),
            held=("branch/10", "org/claims"),
            lost=threading.Event(),
        )
        return sv, work.Candidate(10, HEAD, final_resolution=True), live

    def test_review_errors_back_off_then_cap(self):
        import time

        survey_mod = importlib.import_module("tauceti_worker.survey")
        from tauceti_worker.constants import MAX_REVIEW_ERRORS, REVIEW_ERROR_BACKOFF_S

        p = PRInfo.from_json(row(10, "Other")["pr"])
        counters = self.w.counters
        now = time.time()
        self.assertEqual(survey_mod._review_error_state(counters, p, 0, now), "ready")
        self.counter_values[survey_mod.review_error_key(10)] = int(now)
        self.assertEqual(survey_mod._review_error_state(counters, p, 1, now), "backoff")
        self.assertEqual(survey_mod._review_error_state(counters, p, 1, now + REVIEW_ERROR_BACKOFF_S + 1), "ready")
        self.assertEqual(
            survey_mod._review_error_state(counters, p, 3, now + 3 * REVIEW_ERROR_BACKOFF_S), "backoff", "doubles"
        )
        self.assertEqual(survey_mod._review_error_state(counters, p, MAX_REVIEW_ERRORS, now + 10**9), "capped")
        # An error streak from before the back-off existed carries no timestamp: retried at once.
        self.counter_values.pop(survey_mod.review_error_key(10))
        self.assertEqual(survey_mod._review_error_state(counters, p, 3, now), "ready")

    def test_a_pr_at_the_review_error_cap_is_offered_for_closing_only_if_maintained(self):
        survey_mod = importlib.import_module("tauceti_worker.survey")
        from tauceti_worker.constants import MAX_REVIEW_ERRORS

        for mine in (True, False):
            with self.subTest(mine=mine):
                sv = work.Survey(worker_id="test", me_login="science" if mine else "someone-else")
                p = PRInfo.from_json(row(10, "Other")["pr"])
                c = work.Candidate(10, HEAD, attempts=MAX_REVIEW_ERRORS, budget=MAX_REVIEW_ERRORS)
                survey_mod._file_review_candidate(sv, self.w.counters, p, c)
                self.assertEqual(sv.review_capped, [10])
                self.assertEqual([x.close_at_review_cap for x in sv.reviewable.actionable], [True] if mine else [])
                self.assertEqual([x.pr for x in sv.reviewable.suppressed], [] if mine else [10])
        # A declined close waits before it is offered again.
        self.counter_values[survey_mod.review_cap_close_key(10)] = 2**40
        sv = work.Survey(worker_id="test", me_login="science")
        survey_mod._file_review_candidate(sv, self.w.counters, PRInfo.from_json(row(10, "Other")["pr"]), c)
        self.assertEqual((sv.reviewable.actionable, [x.pr for x in sv.reviewable.suppressed]), ([], [10]))

    def test_the_review_error_cap_closes_a_maintained_pr_without_a_model_call(self):
        survey_mod = importlib.import_module("tauceti_worker.survey")
        from tauceti_worker.constants import MAX_REVIEW_ERRORS

        sv, _, live = self.spent_fixture()
        self.w.cfg.logdir = self.w.cfg.state
        self.counter_values["review-err-10"] = MAX_REVIEW_ERRORS
        self.w.rs.gh_meta = lambda *a, **k: SimpleNamespace(data={}, provenance="fresh")
        self.w.rs.ledger_clean_head = lambda pr: ""
        c = work.Candidate(10, HEAD, close_at_review_cap=True)

        def close(argv, **kwargs):
            live["state"] = "CLOSED"
            return SimpleNamespace(returncode=0)

        with (
            patch("tauceti_worker.github_outbox.pending_for", return_value=False),
            patch.object(work, "_check_stage_read_quota"),
            patch.object(work, "_still_actionable", side_effect=AssertionError("no review re-read")),
            patch.object(work, "_effective_authoring_profile", side_effect=AssertionError("no model path")),
            patch.object(work, "gh_run", side_effect=close) as mutation,
        ):
            self.assertEqual(work.dispatch("review", self.w, sv, c, self.opts), 0)
        argv = mutation.call_args.args[0]
        self.assertEqual(argv[:4], ["gh", "pr", "close", "10"])
        self.assertIn(f"failed {MAX_REVIEW_ERRORS} times", argv[argv.index("--comment") + 1])
        self.assertGreater(self.counter_values[survey_mod.review_cap_close_key(10)], 0)
        self.w.claims.release.assert_called_once()

    def test_the_review_error_cap_never_closes_a_kept_foreign_or_since_reviewed_pr(self):
        from tauceti_worker.constants import MAX_REVIEW_ERRORS

        cases = (
            ({"labels": [{"name": "keep"}]}, "", "fresh", MAX_REVIEW_ERRORS),
            ({"author": {"login": "peer"}}, "", "fresh", MAX_REVIEW_ERRORS),
            ({}, HEAD, "fresh", MAX_REVIEW_ERRORS),  # a peer reviewed the head since the survey
            ({}, "", "fetch_failed", MAX_REVIEW_ERRORS),  # review state unreadable
            ({}, "", "fresh", 0),  # this host's review succeeded since the survey
        )
        for changes, clean, provenance, errors in cases:
            with self.subTest(changes=changes, clean=clean, provenance=provenance, errors=errors):
                sv, _, _ = self.spent_fixture(**changes)
                self.w.cfg.logdir = self.w.cfg.state
                self.counter_values["review-err-10"] = errors
                self.w.rs.gh_meta = lambda *a, provenance=provenance, **k: SimpleNamespace(
                    data={}, provenance=provenance
                )
                self.w.rs.ledger_clean_head = lambda pr, clean=clean: clean
                with patch.object(work, "gh_run") as mutation:
                    self.assertIsNone(work._close_review_capped_pr(self.w, sv, work.Candidate(10, HEAD)))
                mutation.assert_not_called()

    def test_a_branch_scope_keeps_reviews_but_limits_automatic_closure_to_matching_branches(self):
        survey_mod = importlib.import_module("tauceti_worker.survey")
        from tauceti_worker import peer_claims
        from tauceti_worker.constants import MAX_FIX_ROUNDS_WITHOUT_APPROVAL, MAX_REVIEW_ERRORS

        shared = tempfile.TemporaryDirectory()
        self.addCleanup(shared.cleanup)
        p = PRInfo.from_json(row(10, "Other")["pr"])  # head branch roadmap/work
        for pattern, closes in (("-alpha$", False), ("/work$", True)):
            with (
                self.subTest(pattern=pattern),
                patch.dict(os.environ, TAUCETI_OWN_BRANCHES=pattern, TAUCETI_GITHUB_SHARED_DIR=shared.name),
            ):
                sv = work.Survey(worker_id="test", me_login="science")
                survey_mod._file_review_candidate(sv, self.w.counters, p, work.Candidate(10, HEAD))
                self.assertEqual([x.pr for x in sv.reviewable.actionable], [10], "reviewed either way")
                sv = work.Survey(worker_id="test", me_login="science")
                capped = work.Candidate(10, HEAD, attempts=MAX_REVIEW_ERRORS, budget=MAX_REVIEW_ERRORS)
                survey_mod._file_review_candidate(sv, self.w.counters, p, capped)
                self.assertEqual([x.close_at_review_cap for x in sv.reviewable.actionable], [True] if closes else [])
                self.assertEqual([x.pr for x in sv.reviewable.suppressed], [] if closes else [10])
                for close in (work._close_review_capped_pr, work._close_spent_pr, work._close_capped_pr):
                    with self.subTest(route=close.__name__):
                        sv, c, live = self.spent_fixture()
                        self.w.cfg.logdir = self.w.cfg.state
                        self.counter_values["review-err-10"] = MAX_REVIEW_ERRORS
                        self.counter_values.pop(survey_mod.review_cap_close_key(10), None)
                        self.w.rs.ledger_clean_head = lambda pr: ""
                        for n in range(MAX_FIX_ROUNDS_WITHOUT_APPROVAL):
                            peer_claims.note_fixed_head(work._claim_scope(self.w), 10, f"{n:040x}")

                        def closed(argv, live=live, **kwargs):
                            live["state"] = "CLOSED"
                            return SimpleNamespace(returncode=0)

                        with patch.object(work, "gh_run", side_effect=closed) as mutation:
                            self.assertEqual(close(self.w, sv, c), 0 if closes else None)
                        self.assertEqual(mutation.called, closes)

    def test_review_throttles_never_hold_back_a_review_cap_close(self):
        sv = work.Survey(worker_id="test", me_login="science")
        sv.open_prs = [PRInfo.from_json(row(10, "Other")["pr"])]
        sv.reviewable.actionable = [work.Candidate(10, HEAD, close_at_review_cap=True)]
        work.throttle_review(sv, SimpleNamespace(review_min_queue=5, review_min_age=0))
        self.assertEqual([c.pr for c in sv.reviewable.actionable], [10])

    def test_unlimited_bump_is_not_redirected_to_closure_by_its_attempt_count(self):
        sv, c, _ = self.spent_fixture()
        c.final_resolution = False
        sv.open_prs[0] = SimpleNamespace(number=10, author="bot", automatic_bump=True)
        with (
            patch("tauceti_worker.github_outbox.pending_for", return_value=False),
            patch.object(work, "_check_stage_read_quota"),
            patch.object(work, "_close_spent_pr") as close,
            patch.object(work, "_effective_authoring_profile", side_effect=RuntimeError("normal model path")),
        ):
            with self.assertRaisesRegex(RuntimeError, "normal model path"):
                work.dispatch("fix", self.w, sv, c, self.opts)
        close.assert_not_called()

    def test_exhausted_head_closes_without_another_model_call(self):
        sv, c, live = self.spent_fixture()

        def close(*args, **kwargs):
            live["state"] = "CLOSED"
            return SimpleNamespace(returncode=0)

        with patch.object(work, "gh_run", side_effect=close) as mutation:
            # gh_run is the existing quota-aware mutation transport.
            self.assertEqual(work._close_spent_pr(self.w, sv, c), 0)
        mutation.assert_called_once()
        self.w.claims.release.assert_called_once()
        self.assertEqual(self.counter_values[f"fix-10-{HEAD[:12]}"], 3)

    def test_exhausted_closure_preserves_live_author_head_and_holds(self):
        for changes in (
            {"labels": [{"name": "hold"}]},
            {"headRefOid": "b" * 40},
            {"author": {"login": "peer"}},
            {"isDraft": True},
        ):
            with self.subTest(changes=changes):
                sv, c, _ = self.spent_fixture(**changes)
                with patch.object(work, "gh_run") as mutation:
                    self.assertIsNone(work._close_spent_pr(self.w, sv, c))
                mutation.assert_not_called()

    def test_exhausted_closure_waits_for_pending_contest_and_fresh_evidence(self):
        sv, c, _ = self.spent_fixture()
        self.w.rs.newest_contest_reply = lambda *a, **k: {"id": 123}
        with patch.object(work, "gh_run") as mutation:
            self.assertIsNone(work._close_spent_pr(self.w, sv, c))
        mutation.assert_not_called()
        self.w.rs.newest_contest_reply = lambda *a, **k: None
        self.w.rs.gh_meta = lambda *a, **k: SimpleNamespace(data={}, provenance="fetch_failed")
        c.partial_history = True
        with patch.object(work, "gh_run") as mutation:
            self.assertIsNone(work._close_spent_pr(self.w, sv, c))
        mutation.assert_not_called()

    def test_spent_owned_rebase_is_selected_for_closure(self):
        from tauceti_worker.survey import MAX_REBASE_ATTEMPTS

        self.opts.only = ["rebase"]
        flags = []
        self.counter_values["rebase-pr-10"] = MAX_REBASE_ATTEMPTS
        self.run_round(
            [row(10, "Other", mergeable="CONFLICTING")], lambda stage, c: flags.append(c.final_resolution) or 0
        )
        self.assertEqual(self.calls[0][:2], ("rebase", 10))
        self.assertEqual(flags, [True])
        self.counter_values["rebase-pr-10"] = MAX_REBASE_ATTEMPTS - 1
        self.run_round(
            [row(10, "Other", mergeable="CONFLICTING")], lambda stage, c: flags.append(c.final_resolution) or 0
        )
        self.assertEqual(flags, [True, False])

    def rebase_fixture(self, author="science", **changes):
        from tauceti_worker.survey import MAX_REBASE_ATTEMPTS, Counters

        sv, _, live = self.spent_fixture(**{"mergeable": "CONFLICTING", "baseRefName": "main", **changes})
        sv.open_prs = [PRInfo.from_json(row(10, "Other", author=author, mergeable="CONFLICTING")["pr"])]
        self.w.counters = Counters(self.w.cfg)
        key = self.w.counters.rebase_budget_key(10)
        self.w.counters.write(key, MAX_REBASE_ATTEMPTS)
        return sv, work.Candidate(10, HEAD, rebase_budget_key=key, final_resolution=True), live

    def test_spent_rebase_budget_closes_without_another_model_call(self):
        sv, c, live = self.rebase_fixture()

        def close(*args, **kwargs):
            live["state"] = "CLOSED"
            return SimpleNamespace(returncode=0)

        with patch.object(work, "gh_run", side_effect=close) as mutation:
            self.assertEqual(work._close_spent_pr(self.w, sv, c, stage="rebase"), 0)
        comment = mutation.call_args.args[0][-1]
        self.assertIn(f"could not bring this branch up to date with `main` at head `{HEAD}`", comment)
        self.assertIn("The branch is retained", comment)
        self.w.claims.release.assert_called_once()
        self.assertEqual(self.w.counters.read(c.rebase_budget_key), 3)

    def test_spent_rebase_closure_not_confirmed_raises(self):
        sv, c, _ = self.rebase_fixture()
        with patch.object(work, "gh_run") as mutation:
            with self.assertRaisesRegex(NoProgress, "closure not confirmed"):
                work._close_spent_pr(self.w, sv, c, stage="rebase")
        mutation.assert_called_once()
        self.w.claims.release.assert_called_once()

    def test_spent_rebase_closure_guards_leave_the_pr_open(self):
        from tauceti_worker.survey import MAX_REBASE_ATTEMPTS

        cases = {
            "label": ({"labels": [{"name": "do-not-close"}]}, None),
            "draft": ({"isDraft": True}, None),
            "moved head": ({"headRefOid": "b" * 40}, None),
            "live author": ({"author": {"login": "peer"}}, None),
            "now mergeable": ({"mergeable": "MERGEABLE"}, None),
            "requested handoff": (
                {"mergeable": "MERGEABLE", "labels": [{"name": "needs-rebase"}]},
                lambda sv, c: setattr(self.w.gh, "rebase_requested", lambda *a: True),
            ),
            "surveyed author": (
                {},
                lambda sv, c: setattr(sv, "open_prs", [PRInfo.from_json(row(10, "Other", author="peer")["pr"])]),
            ),
            "bump": (
                {},
                lambda sv, c: setattr(
                    sv, "open_prs", [SimpleNamespace(number=10, author="science", automatic_bump=True)]
                ),
            ),
            "foreign base": ({}, lambda sv, c: setattr(c, "foreign_repair_base", "c" * 40)),
            "not spent": ({}, lambda sv, c: self.w.counters.write(c.rebase_budget_key, MAX_REBASE_ATTEMPTS - 1)),
            "checkpoint renewed": (
                {},
                lambda sv, c: (self.w.cfg.state / "rebase-progress-10.json").write_text(
                    '{"schema":"tauceti-rebase-progress/v1","checkpoint":{"head":"' + "b" * 40 + '"}}'
                ),
            ),
        }
        for name, (changes, adjust) in cases.items():
            with self.subTest(name):
                (self.w.cfg.state / "rebase-progress-10.json").unlink(missing_ok=True)
                sv, c, _ = self.rebase_fixture(**changes)
                if adjust:
                    adjust(sv, c)
                with (
                    patch("tauceti_worker.state_repair.repair_selected"),
                    patch.object(work, "gh_run") as mutation,
                ):
                    self.assertIsNone(work._close_spent_pr(self.w, sv, c, stage="rebase"))
                mutation.assert_not_called()

    def closure_route(self, route):
        from tauceti_worker.constants import MAX_REVIEW_ERRORS

        if route == "rebase":
            sv, c, _ = self.rebase_fixture()
            return lambda: work._close_spent_pr(self.w, sv, c, stage="rebase")
        if route == "fix-ci":
            sv, c, _ = self.ci_fixture()
            return lambda: work._close_spent_pr(self.w, sv, c, stage="fix-ci")
        sv, c, _ = self.spent_fixture()
        if route == "fix cap":
            return lambda: work._close_capped_pr(self.w, sv, c)
        self.w.cfg.logdir = self.w.cfg.state
        self.counter_values["review-err-10"] = MAX_REVIEW_ERRORS
        self.w.rs.gh_meta = lambda *a, **k: SimpleNamespace(data={}, provenance="fresh")
        self.w.rs.ledger_clean_head = lambda pr: ""
        return lambda: work._close_review_capped_pr(self.w, sv, work.Candidate(10, HEAD))

    def test_every_closure_requires_a_held_claim(self):
        from tauceti_worker import claim_outage
        from tauceti_worker.round import Claims

        counters = self.w.counters
        # A claim error defers within the outage wait, then proceeds unclaimed; neither closes.
        for route in ("rebase", "fix-ci", "fix cap", "review cap"):
            for wait in ("600", "0"):
                with self.subTest(route=route, wait=wait):
                    self.w.counters = counters
                    (self.w.cfg.state / claim_outage.STATE_FILE).unlink(missing_ok=True)
                    close = self.closure_route(route)
                    self.w.claims = Claims(self.w.cfg, SimpleNamespace(add_cleanup=Mock()))
                    with (
                        patch.dict(os.environ, {"TAUCETI_CLAIM_UNREACHABLE_WAIT_S": wait}),
                        patch("tauceti_worker.round.claims_repo", return_value="org/claims"),
                        patch("tauceti_worker.round.subprocess.run", return_value=SimpleNamespace(returncode=2)),
                        patch.object(work, "gh_run") as mutation,
                    ):
                        if wait == "0":
                            self.assertIsNone(close())
                        else:
                            with self.assertRaises(GitHubUnavailable):
                                close()
                    self.assertIsNone(self.w.claims.held)
                    mutation.assert_not_called()
            with self.subTest(route=route, lost=True):
                self.w.counters = counters
                close = self.closure_route(route)
                self.w.claims.lost.set()
                with patch.object(work, "gh_run") as mutation:
                    self.assertIsNone(close())
                mutation.assert_not_called()

    def test_spent_rebase_closure_rechecks_the_budget_after_claim_and_reads(self):
        from dataclasses import replace

        for during in ("claim", "live read"):
            with self.subTest(during=during):
                (self.w.cfg.state / "rebase-progress-10.json").unlink(missing_ok=True)
                sv, c, live = self.rebase_fixture()
                healthy = replace(
                    sv.open_prs[0], mergeable="MERGEABLE", build_success=True, build_failed=False, build_status_at=100
                )

                def renew(*args, healthy=healthy, **kwargs):
                    self.w.counters.observe_rebase_progress(healthy, handoff=False)
                    return True

                if during == "claim":
                    self.w.claims.begin_branch_work.side_effect = renew
                else:
                    self.w.gh.pr_view = lambda *a, live=live, renew=renew: renew() and dict(live)
                with patch.object(work, "gh_run") as mutation:
                    self.assertIsNone(work._close_spent_pr(self.w, sv, c, stage="rebase"))
                mutation.assert_not_called()
                self.assertNotEqual(self.w.counters.rebase_budget_key(10), c.rebase_budget_key)

    def test_spent_rebase_dispatch_goes_to_closure(self):
        sv, c, _ = self.rebase_fixture()
        with (
            patch("tauceti_worker.github_outbox.pending_for", return_value=False),
            patch.object(work, "_check_stage_read_quota"),
            patch.object(work, "_close_spent_pr", return_value=0) as close,
        ):
            self.assertEqual(work.dispatch("rebase", self.w, sv, c, self.opts), 0)
        self.assertEqual(close.call_args.kwargs["stage"], "rebase")

    def test_spent_owned_fix_ci_is_selected_for_closure_only_on_failure(self):
        from tauceti_worker.survey import MAX_CI_PR_ATTEMPTS

        self.opts.only = ["fix-ci", "roadmap"]
        self.counter_values["ci-pr-10"] = MAX_CI_PR_ATTEMPTS
        flags = []
        cases = (
            ("FAILURE", HEAD, [("fix-ci", 10)]),
            ("ERROR", HEAD, [("roadmap", 0)]),
            # A head that no attempt of this worker pushed after merging main is not closed.
            ("FAILURE", "", [("roadmap", 0)]),
            ("FAILURE", "b" * 40, [("roadmap", 0)]),
        )
        for state, merged, expected in cases:
            with self.subTest(state=state, merged=merged):
                self.merged_heads[10] = merged
                pr = row(10, "Other")
                pr["pr"]["statusCheckRollup"] = [{"context": "build", "state": state}]
                self.run_round([pr], lambda stage, c: flags.append(c.final_resolution) or 0)
                self.assertEqual([(s, n) for s, n, *_ in self.calls][:1], expected)
        self.assertEqual(flags[:1], [True])

    def ci_fixture(self, **changes):
        rollup = [{"context": "build", "state": "FAILURE"}]
        changes = {"statusCheckRollup": rollup, "headRefName": "roadmap/work", "baseRefName": "main", **changes}
        sv, _, live = self.spent_fixture(**changes)
        self.counter_values[f"ci-10-{HEAD[:12]}"] = 3
        self.merged_heads[10] = HEAD
        self.build_status = {"state": "failure", "description": VERDICT}
        self.w.gh.commit_status_detail = lambda sha, context: dict(self.build_status)
        self.build_history = None  # every `build` row on the head, newest first; None: the newest alone
        self.w.gh.commit_status_history = lambda sha, context: (
            [dict(self.build_status)] if self.build_history is None else self.build_history
        )
        return sv, work.Candidate(10, HEAD, final_resolution=True), live

    def test_spent_fix_ci_closure_needs_a_failure_after_this_heads_main_merge(self):
        # The per-PR budget is spent, but this head never had an attempt of its own (a fresh push),
        # or its red build predates the attempt (an infrastructure failure the attempt left alone).
        for name, merged in (("fresh head", ""), ("older merged head", "b" * 40)):
            for state in ("FAILURE", "ERROR"):
                with self.subTest(name, state=state):
                    self.counter_values.clear()
                    sv, c, _ = self.ci_fixture(statusCheckRollup=[{"context": "build", "state": state}])
                    self.counter_values.update({f"ci-10-{HEAD[:12]}": 0, "ci-pr-10": 5})
                    self.merged_heads[10] = merged
                    with patch.object(work, "gh_run") as mutation:
                        self.assertIsNone(work._close_spent_pr(self.w, sv, c, stage="fix-ci"))
                    mutation.assert_not_called()
                    self.w.claims.begin_branch_work.assert_not_called()

    def ci_attempt(
        self,
        *,
        before,
        pushed,
        compare="ahead",
        owner="science",
        published=None,
        status=None,
        bubble=False,
        recorded=None,
        source=None,
        base="main",
        retargeted=None,
    ):
        """Run do_fix_ci with the agent replaced: it moves the live head to `pushed`. `recorded` is a
        head an earlier last attempt recorded; `source` the round's source binding; `base` the PR's
        live base at launch (None: absent), and `retargeted` its base once the agent has pushed."""
        from tauceti_worker.survey import Counters

        main = "c" * 40
        sv = work.Survey(worker_id="test", me_login="science")
        sv.open_prs = [PRInfo.from_json(row(10, "Other", author=owner)["pr"])]
        self.w.counters = Counters(SimpleNamespace(state=Path(tempfile.mkdtemp(dir=self.tmp.name))))
        for key, value in before.items():
            self.w.counters.write(key, value)
        if recorded:
            self.w.counters.record_ci_main_merge(
                10, start="0" * 40, head=recorded, base="main", main=main, failure=VERDICT
            )
        live = {"state": "OPEN", "headRefOid": HEAD} | ({"baseRefName": base} if base else {})
        reads = []

        def api_jq(path, jq):
            reads.append(path)
            return main if path.endswith("/git/ref/heads/main") else compare

        status = {"state": "failure", "description": VERDICT} if status is None else status

        def commit_status_detail(sha, context):
            reads.append(f"status {sha} {context}")
            return dict(status)

        self.w.gh = SimpleNamespace(
            api_jq=api_jq, pr_view=lambda *_: dict(live), commit_status_detail=commit_status_detail
        )
        prompts = []

        def agent(_w, _sv, c, *args, extra_prompt="", **kwargs):
            prompts.append(extra_prompt)
            live["headRefOid"] = pushed
            if retargeted:
                live["baseRefName"] = retargeted
            if published is None and pushed != HEAD:
                c.progress = {"published": pushed}  # this round's git-safe-push receipt
            elif published:
                c.progress = {"published": published}
            return 0

        with source or contextlib.nullcontext(), patch.object(work, "_do_fixlike", side_effect=agent):
            self.assertEqual(work.do_fix_ci(self.w, sv, work.Candidate(10, HEAD), self.opts, bubble), 0)
        return prompts[0], reads, main

    def test_last_fix_ci_attempt_merges_main_and_records_the_pushed_head(self):
        pushed = "d" * 40
        cases = {
            "last per-head attempt": ({f"ci-10-{HEAD[:12]}": 2}, "ahead", pushed),
            "last per-PR attempt": ({"ci-pr-10": 4}, "ahead", pushed),
            "base already contained": ({"ci-pr-10": 4}, "identical", pushed),
            "pushed without the merge": ({"ci-pr-10": 4}, "diverged", ""),
            "nothing pushed": ({"ci-pr-10": 4}, "ahead", ""),
            "budget left": ({"ci-pr-10": 3}, "ahead", ""),
        }
        for name, (before, compare, recorded) in cases.items():
            with self.subTest(name):
                head = HEAD if name == "nothing pushed" else pushed
                extra, reads, main = self.ci_attempt(before=before, pushed=head, compare=compare)
                if name == "budget left":
                    self.assertEqual(extra, "")
                    self.assertEqual(reads, [])
                else:
                    self.assertIn("git merge --no-edit origin/main", extra)
                    self.assertIn("closed without another repair attempt", extra)
                self.assertEqual(self.w.counters.ci_main_merge_head(10), recorded)
                if recorded:
                    self.assertIn(f"compare/{main}...{pushed}", reads[-1])

    def test_last_fix_ci_attempt_records_only_its_own_live_push(self):
        # A peer's fresh head is not this round's push: no receipt, or a receipt the peer overtook.
        for name, published in (("no receipt", ""), ("overtaken", "e" * 40)):
            with self.subTest(name):
                self.ci_attempt(before={"ci-pr-10": 4}, pushed="d" * 40, published=published)
                self.assertEqual(self.w.counters.ci_main_merge_head(10), "")

    def test_last_fix_ci_attempt_on_another_authors_pr_does_not_merge_main(self):
        extra, reads, _ = self.ci_attempt(before={"ci-pr-10": 4}, pushed="d" * 40, owner="peer")
        self.assertEqual((extra, reads), ("", []))
        self.assertEqual(self.w.counters.ci_main_merge_head(10), "")

    def test_last_fix_ci_attempt_on_another_base_does_not_merge_main(self):
        # Its build is against that other base, so it is no evidence even once the PR targets main,
        # whether the PR is retargeted later or while the attempt runs.
        for base, retargeted in (("release", None), ("release", "main"), (None, None)):
            with self.subTest(base=base, retargeted=retargeted):
                extra, reads, _ = self.ci_attempt(
                    before={"ci-pr-10": 4}, pushed="d" * 40, base=base, retargeted=retargeted
                )
                self.assertEqual((extra, reads), ("", []))
                self.assertEqual(self.w.counters.ci_main_merge_head(10), "")

    def test_a_pr_retargeted_during_the_last_fix_ci_attempt_is_not_recorded(self):
        extra, _, _ = self.ci_attempt(before={"ci-pr-10": 4}, pushed="d" * 40, retargeted="release")
        self.assertIn("git merge --no-edit origin/main", extra)
        self.assertEqual(self.w.counters.ci_main_merge_head(10), "")

    def test_failure_after_the_last_attempts_main_merge_closes_the_pr(self):
        pushed = "d" * 40
        self.ci_attempt(before={"ci-pr-10": 4}, pushed=pushed)
        counters = self.w.counters
        sv, _, live = self.ci_fixture(headRefOid=pushed)
        self.w.counters = counters
        c = work.Candidate(10, pushed, final_resolution=True)
        with patch.object(work, "gh_run", side_effect=lambda *a, **k: live.update(state="CLOSED")) as mutation:
            self.assertEqual(work._close_spent_pr(self.w, sv, c, stage="fix-ci"), 0)
        self.assertIn(f"could not make CI pass at head `{pushed}`", mutation.call_args.args[0][-1])

    def test_ci_failure_signature_is_only_a_completed_verdict(self):
        from tauceti_worker.survey import ci_failure_signature

        self.assertEqual(ci_failure_signature("failure", VERDICT), VERDICT)
        # Bors staging appends a note on repair outputs, which varies from run to run.
        self.assertEqual(ci_failure_signature("failure", VERDICT + "; reused 12 repair outputs"), VERDICT)
        self.assertEqual(
            ci_failure_signature("FAILURE", "a pre-build source check   failed; see the failed guard step"),
            "a pre-build source check failed",
        )
        for state, description in (
            ("error", VERDICT),
            ("pending", VERDICT),
            ("success", "ok"),
            ("failure", ""),
            ("failure", "infrastructure failure: the CI host ran out of threads; CI recovery retries once"),
            ("failure", "infrastructure failure: a runner setup step failed; CI recovery retries once"),
            ("failure", "build not run \u2014 complete source fetch failed; re-run pr-build"),
            ("failure", "build not run \u2014 tested H/B/T identity missing or invalid"),
            ("failure", "build not run \u2014 see the scope check"),
            ("failure", "dot-notation lint did not complete; re-run pr-build"),
            # The probe can fail to execute (Lean unable to inspect Mathlib), not only reject sources.
            ("failure", "shim expiry probe failed \u2014 see failed checker step"),
            # These checks report their own failure to execute (a killed Lean driver, a bubblewrap
            # launch failure) with the same description as a rejection.
            ("failure", "import header preflight failed \u2014 see importing-file/header diagnostics"),
            ("failure", "shim expiry metadata invalid \u2014 see failed checker step"),
            ("failure", "Mathlib replacements landed \u2014 autonomous shim migration required"),
            ("failure", "integration with captured main conflicts; the PR needs a rebase onto main, see H/B in run"),
            ("failure", "a description PR CI does not use yet"),
        ):
            with self.subTest(state=state, description=description):
                self.assertEqual(ci_failure_signature(state, description), "")

    def test_spent_fix_ci_closure_needs_the_same_failure_on_the_merged_head(self):
        other = "import header preflight failed \u2014 see importing-file/header diagnostics"
        infra = "infrastructure failure: the build ran past the hosted runner time limit; CI recovery retries once"
        cases = {
            "different verdict": ({"state": "failure", "description": other}, True),
            # Both are source verdicts, but not the one the last attempt set out to repair.
            "the other source verdict": (
                {"state": "failure", "description": "a pre-build source check failed; see the failed guard step"},
                True,
            ),
            "infrastructure as FAILURE": ({"state": "failure", "description": infra}, True),
            "build never ran": ({"state": "failure", "description": "build not run \u2014 see the scope check"}, True),
            "shim probe error": (
                {"state": "failure", "description": "shim expiry probe failed \u2014 see failed checker step"},
                True,
            ),
            # Not a completed failure: no evidence either way, so the head is not declined for good.
            "unreadable": ({}, False),
            "pending re-run": ({"state": "pending", "description": VERDICT}, False),
        }
        for name, (status, declined) in cases.items():
            with self.subTest(name):
                self.counter_values.clear()
                self.declined.clear()
                sv, c, _ = self.ci_fixture()
                self.build_status = status
                with patch.object(work, "gh_run") as mutation:
                    self.assertIsNone(work._close_spent_pr(self.w, sv, c, stage="fix-ci"))
                mutation.assert_not_called()
                self.assertEqual(self.declined, [(10, HEAD)] if declined else [])

    def test_spent_fix_ci_closure_needs_the_base_the_last_attempt_merged(self):
        # A retarget leaves the head and its failed status as they were, and starts no build.
        def absent(live):
            del live["baseRefName"]

        cases = {
            "retargeted": ("main", "main", lambda live: live.update(baseRefName="release")),
            "base absent": ("main", "main", absent),
            "base null": ("main", "main", lambda live: live.update(baseRefName=None)),
            "attempt merged another base": ("main", "release", lambda live: None),
            "record without a base": ("main", "", lambda live: None),
            "worker serves another base": ("release", "main", lambda live: None),
        }
        for name, (served, merged, change) in cases.items():
            with self.subTest(name), patch.dict(os.environ, {"TAUCETI_BASE_BRANCH": served}):
                self.declined.clear()
                sv, c, live = self.ci_fixture()
                self.merged_base = merged
                change(live)
                with patch.object(work, "gh_run") as mutation:
                    self.assertIsNone(work._close_spent_pr(self.w, sv, c, stage="fix-ci"))
                mutation.assert_not_called()
                # Targeting the merged base again makes the evidence good again.
                self.assertEqual(self.declined, [])
        # Another configured base closes on its own evidence, and the comment names it.
        with patch.dict(os.environ, {"TAUCETI_BASE_BRANCH": "release"}):
            sv, c, live = self.ci_fixture(baseRefName="release")
            self.merged_base = "release"
            with patch.object(work, "gh_run", side_effect=lambda *a, **k: live.update(state="CLOSED")) as mutation:
                self.assertEqual(work._close_spent_pr(self.w, sv, c, stage="fix-ci"), 0)
        self.assertIn("last attempt that merged `release`", mutation.call_args.args[0][-1])

    def test_spent_fix_ci_closure_ignores_the_repair_output_note(self):
        sv, c, live = self.ci_fixture()
        self.build_status = {"state": "failure", "description": VERDICT + "; no repair outputs"}
        with patch.object(work, "gh_run", side_effect=lambda *a, **k: live.update(state="CLOSED")) as mutation:
            self.assertEqual(work._close_spent_pr(self.w, sv, c, stage="fix-ci"), 0)
        self.assertIn(f"still fails the same way ({VERDICT})", mutation.call_args.args[0][-1])
        self.assertEqual(self.declined, [])

    def test_last_fix_ci_attempt_without_a_verdict_does_not_merge_main(self):
        # An infrastructure failure, a build that never ran or a re-run in progress is no failure to
        # compare against later, so the last attempt runs as an ordinary one and records nothing.
        for status in (
            {
                "state": "failure",
                "description": "infrastructure failure: a runner setup step failed; CI recovery retries once",
            },
            {"state": "failure", "description": "build not run \u2014 complete source fetch failed; re-run pr-build"},
            {"state": "pending", "description": ""},
            {},
        ):
            with self.subTest(status=status):
                extra, reads, _ = self.ci_attempt(before={"ci-pr-10": 4}, pushed="d" * 40, status=status)
                self.assertEqual(extra, "")
                self.assertIn(f"status {HEAD} build", reads)
                self.assertEqual(self.w.counters.ci_main_merge_head(10), "")

    def test_last_fix_ci_attempt_in_bubble_does_not_merge_main(self):
        # A bubble push leaves no git-safe-push receipt on the host, so it could never be recorded.
        extra, reads, _ = self.ci_attempt(before={"ci-pr-10": 4}, pushed="d" * 40, bubble=True)
        self.assertEqual((extra, reads), ("", []))
        self.assertEqual(self.w.counters.ci_main_merge_head(10), "")

    def test_a_later_fix_ci_attempt_drops_the_head_an_earlier_one_recorded(self):
        # HEAD was recorded by an earlier last attempt (its per-head budget, say). The attempt that
        # spends the per-PR budget leaves no evidence of its own: it pushed nothing, or found no
        # verdict to compare. The earlier record is not evidence about this final attempt.
        infra = {"state": "failure", "description": "infrastructure failure: a runner setup step failed"}
        for name, status in (("nothing pushed", None), ("no verdict to compare", infra)):
            with self.subTest(name):
                self.ci_attempt(before={"ci-pr-10": 4}, pushed=HEAD, status=status, recorded=HEAD)
                self.assertEqual(self.w.counters.ci_main_merge_head(10), "")
                counters = self.w.counters
                sv, c, _ = self.ci_fixture()
                self.w.counters = counters
                with patch.object(work, "gh_run") as mutation:
                    self.assertIsNone(work._close_spent_pr(self.w, sv, c, stage="fix-ci"))
                mutation.assert_not_called()

    def test_spent_fix_ci_closure_needs_every_build_on_the_head_to_fail_that_way(self):
        # The newest `build` row carries the repaired verdict, but an earlier run on the same head
        # ended otherwise (CI recovery retried an infrastructure failure, say): every build on the
        # final head must fail with the verdict seen before the attempt.
        newest = {"state": "failure", "description": VERDICT}
        infra = "infrastructure failure: the CI host ran out of threads; CI recovery retries once"
        cases = {
            "infrastructure, then the verdict": ([newest, {"state": "failure", "description": infra}], True),
            "another verdict, then this one": (
                [newest, {"state": "failure", "description": "a pre-build source check failed"}],
                True,
            ),
            "an error, then the verdict": ([newest, {"state": "error", "description": VERDICT}], True),
            "green, then red": ([newest, {"state": "success", "description": "build passed"}], True),
            # No evidence either way: the head is left open this time, not declined for good.
            "history unreadable": ("unreadable", False),
            "history without a completed row": ([{"state": "pending", "description": ""}], False),
            # A re-run that started between the newest-status read and the history read is still running.
            "a re-run just started": ([{"state": "pending", "description": "re-running"}, newest], False),
            "a re-run just started after an infrastructure failure": (
                [{"state": "pending", "description": "re-running"}, newest, {"state": "failure", "description": infra}],
                True,
            ),
        }
        for name, (history, declined) in cases.items():
            with self.subTest(name):
                self.counter_values.clear()
                self.declined.clear()
                sv, c, _ = self.ci_fixture()
                self.build_history = history
                if history == "unreadable":
                    self.w.gh.commit_status_history = lambda sha, context: None
                with patch.object(work, "gh_run") as mutation:
                    self.assertIsNone(work._close_spent_pr(self.w, sv, c, stage="fix-ci"))
                mutation.assert_not_called()
                self.assertEqual(self.declined, [(10, HEAD)] if declined else [])
        # Two runs with the verdict, and a pending row between them, still close.
        sv, c, live = self.ci_fixture()
        self.build_history = [
            newest,
            {"state": "pending", "description": "re-running"},
            {"state": "failure", "description": VERDICT + "; reused 3 repair outputs"},
        ]
        with patch.object(work, "gh_run", side_effect=lambda *a, **k: live.update(state="CLOSED")):
            self.assertEqual(work._close_spent_pr(self.w, sv, c, stage="fix-ci"), 0)

    def test_github_build_status_history_is_every_row_of_the_context(self):
        import json

        from tauceti_worker.github import GitHub

        gh = GitHub("org/repo")
        infra = "infrastructure failure: a runner setup step failed"
        rows = [
            {"id": 1, "context": "build", "state": "failure", "description": infra},
            {"id": 3, "context": "build", "state": "failure", "description": VERDICT},
            {"id": 2, "context": "scope", "state": "success", "description": "ok"},
        ]

        def reply(stdout, returncode=0):
            return SimpleNamespace(returncode=returncode, stdout=stdout)

        with patch.object(gh, "_gh", return_value=reply(json.dumps(rows))) as query:
            self.assertEqual(
                gh.commit_status_history(HEAD, "build"),
                [{"state": "failure", "description": VERDICT}, {"state": "failure", "description": infra}],
            )
        self.assertEqual(query.call_args.args[0], ["api", f"repos/org/repo/commits/{HEAD}/statuses?per_page=100"])
        # Unreadable, not a list, or a full page whose older rows would go unseen.
        for stdout, returncode in (
            (json.dumps(rows), 1),
            ("not json", 0),
            (json.dumps({"statuses": rows}), 0),
            (json.dumps([rows[0]] * 100), 0),
        ):
            with self.subTest(stdout=stdout[:20], returncode=returncode):
                with patch.object(gh, "_gh", return_value=reply(stdout, returncode)):
                    self.assertIsNone(gh.commit_status_history(HEAD, "build"))
        with patch.object(gh, "_gh") as query:
            self.assertIsNone(gh.commit_status_history("not-a-sha", "build"))
        query.assert_not_called()

    def test_fix_ci_closure_is_off_for_a_forgejo_round(self):
        # Forgejo support is to follow separately: a round bound to a Forgejo source (even while its
        # activation is deferred) neither sets up closure evidence nor closes, whatever its source
        # can answer.
        from tauceti_worker import worker_sources

        forgejo = SimpleNamespace(repository=SimpleNamespace(key="forgejo:https://git.example/o/r"))
        counters = self.w.counters
        extra, reads, _ = self.ci_attempt(
            before={"ci-pr-10": 4}, pushed="d" * 40, source=worker_sources.deferring(forgejo)
        )
        self.assertEqual((extra, reads), ("", []))
        self.assertEqual(self.w.counters.ci_main_merge_head(10), "")
        # A head that a GitHub round would close stays open.
        self.w.counters = counters
        sv, c, _ = self.ci_fixture()
        with worker_sources.deferring(forgejo), patch.object(work, "gh_run") as mutation:
            self.assertIsNone(work._close_spent_pr(self.w, sv, c, stage="fix-ci"))
        mutation.assert_not_called()
        self.w.claims.begin_branch_work.assert_not_called()

    def test_ci_main_merge_record_keeps_the_failure_and_its_decline(self):
        from tauceti_worker.survey import Counters, ci_failure_recurred_after_main_merge

        counters = Counters(SimpleNamespace(state=Path(self.tmp.name)))
        pushed = "d" * 40
        self.assertEqual(counters.ci_main_merge_base(10), "")
        counters.record_ci_main_merge(10, start=HEAD, head=pushed, base="main", main="c" * 40, failure=VERDICT)
        self.assertEqual((counters.ci_main_merge_head(10), counters.ci_main_merge_failure(10)), (pushed, VERDICT))
        self.assertEqual(counters.ci_main_merge_base(10), "main")
        self.assertTrue(ci_failure_recurred_after_main_merge(counters, 10, pushed))
        counters.decline_ci_main_merge(10, "e" * 40)  # another head: the record stands
        self.assertEqual(counters.ci_main_merge_head(10), pushed)
        counters.decline_ci_main_merge(10, pushed)
        self.assertEqual(counters.ci_main_merge_head(10), "")
        self.assertFalse(ci_failure_recurred_after_main_merge(counters, 10, pushed))
        # A record that names no failure is never evidence.
        counters.record_ci_main_merge(11, start=HEAD, head=pushed, base="main", main="c" * 40, failure="")
        self.assertEqual(counters.ci_main_merge_head(11), "")

    def test_spent_fix_ci_budget_closes_without_another_model_call(self):
        for counters in ({f"ci-10-{HEAD[:12]}": 3}, {f"ci-10-{HEAD[:12]}": 0, "ci-pr-10": 5}):
            with self.subTest(counters=counters):
                sv, c, live = self.ci_fixture()
                self.counter_values.update(counters)

                def closed(*args, live=live, **kwargs):
                    live["state"] = "CLOSED"

                with patch.object(work, "gh_run", side_effect=closed) as mutation:
                    self.assertEqual(work._close_spent_pr(self.w, sv, c, stage="fix-ci"), 0)
                comment = mutation.call_args.args[0][-1]
                self.assertIn(f"could not make CI pass at head `{HEAD}`", comment)
                self.assertIn("The branch is retained", comment)
                self.w.claims.release.assert_called_once()

    def test_spent_fix_ci_closure_not_confirmed_raises(self):
        sv, c, _ = self.ci_fixture()
        with patch.object(work, "gh_run") as mutation:
            with self.assertRaisesRegex(NoProgress, "closure not confirmed"):
                work._close_spent_pr(self.w, sv, c, stage="fix-ci")
        mutation.assert_called_once()
        self.w.claims.release.assert_called_once()

    def test_spent_fix_ci_closure_guards_leave_the_pr_open(self):
        def build(*states):
            return {"statusCheckRollup": [{"context": "build", "state": state} for state in states]}

        def spend_less(sv, c):
            self.counter_values.update({f"ci-10-{HEAD[:12]}": 2, "ci-pr-10": 4})

        cases = {
            "label": ({"labels": [{"name": "keep"}]}, None),
            "draft": ({"isDraft": True}, None),
            "moved head": ({"headRefOid": "b" * 40}, None),
            "live author": ({"author": {"login": "peer"}}, None),
            "pending": (build("PENDING"), None),
            "re-running": (build("FAILURE", "PENDING"), None),
            "green": (build("SUCCESS"), None),
            "error status": (build("ERROR"), None),
            "no build status": (build(), None),
            "lint-repair branch": ({"headRefName": "lint-repair/main"}, None),
            "surveyed author": (
                {},
                lambda sv, c: setattr(sv, "open_prs", [PRInfo.from_json(row(10, "Other", author="peer")["pr"])]),
            ),
            "bump": (
                {},
                lambda sv, c: setattr(
                    sv, "open_prs", [SimpleNamespace(number=10, author="science", automatic_bump=True)]
                ),
            ),
            "not spent": ({}, spend_less),
        }
        for name, (changes, adjust) in cases.items():
            with self.subTest(name):
                self.counter_values.clear()
                sv, c, _ = self.ci_fixture(**changes)
                if adjust:
                    adjust(sv, c)
                with patch.object(work, "gh_run") as mutation:
                    self.assertIsNone(work._close_spent_pr(self.w, sv, c, stage="fix-ci"))
                mutation.assert_not_called()

    def test_spent_fix_ci_closure_rechecks_the_budget_after_claim_and_reads(self):
        for during in ("claim", "live read"):
            with self.subTest(during=during):
                sv, c, live = self.ci_fixture()

                def refund(*args):
                    self.counter_values[f"ci-10-{HEAD[:12]}"] = 2
                    return True

                if during == "claim":
                    self.w.claims.begin_branch_work.side_effect = refund
                else:
                    self.w.gh.pr_view = lambda *a, live=live, refund=refund: refund() and dict(live)
                with patch.object(work, "gh_run") as mutation:
                    self.assertIsNone(work._close_spent_pr(self.w, sv, c, stage="fix-ci"))
                mutation.assert_not_called()

    def test_a_declined_head_is_held_from_the_fix_ci_closure(self):
        from tauceti_worker import incidents
        from tauceti_worker.survey import MAX_CI_PR_ATTEMPTS

        os.environ.update({incidents.ENV: self.tmp.name + "/incidents", incidents.HOLD_ENV: "1"})
        self.addCleanup(os.environ.pop, incidents.ENV)
        self.addCleanup(os.environ.pop, incidents.HOLD_ENV)
        self.opts.only = ["fix-ci", "roadmap"]
        self.counter_values["ci-pr-10"] = MAX_CI_PR_ATTEMPTS
        self.merged_heads[10] = HEAD
        pr = row(10, "Other")
        pr["pr"]["statusCheckRollup"] = [{"context": "build", "state": "FAILURE"}]
        self.run_round([pr])
        self.assertEqual([s for s, *_ in self.calls][:1], ["fix-ci"])
        incidents.record_declined("fix-ci", 10, HEAD, message="declined", repository="org/repo")
        self.run_round([pr])
        self.assertEqual([s for s, *_ in self.calls][:1], ["roadmap"])
        # A decline recorded after the survey: the hold is checked before any fresh read.
        sv, c, _ = self.ci_fixture()
        with patch.object(work, "gh_run") as mutation, patch.object(work, "_still_actionable") as fresh:
            self.assertIsNone(work._close_spent_pr(self.w, sv, c, stage="fix-ci"))
        mutation.assert_not_called()
        fresh.assert_not_called()
        self.w.claims.release.assert_called_once()

    def test_spent_fix_ci_dispatch_goes_to_closure(self):
        sv, c, _ = self.ci_fixture()
        with (
            patch("tauceti_worker.github_outbox.pending_for", return_value=False),
            patch.object(work, "_check_stage_read_quota"),
            patch.object(work, "_close_spent_pr", return_value=0) as close,
        ):
            self.assertEqual(work.dispatch("fix-ci", self.w, sv, c, self.opts), 0)
        self.assertEqual(close.call_args.kwargs["stage"], "fix-ci")

    def test_other_roadmap_maintenance_and_claim_fallthrough(self):
        # Model an independent worker's shuffled order. Claimed and contested
        # heads must not hide the remaining maintenance in a different area.
        rows = [
            row(30, "Algebra"),
            row(20, "PDE"),
            row(10, "Topology"),
            row(15, "Geometry", contest={"id": 1, "rubric": "reuse"}),
        ]
        self.counter_values[f"fix-10-{HEAD[:12]}"] = 3
        with patch.object(work, "age_spread", side_effect=lambda cs: sorted(cs, key=lambda c: -c.pr)):
            _, query, areas = self.run_round(rows, lambda stage, c: None if c.pr in (15, 30, 20) else 0)
        # The author contest is closest to landing (a re-review), so it is offered before the fixes.
        self.assertEqual([(s, n) for s, n, *_ in self.calls], [("review", 15), ("fix", 30), ("fix", 20), ("fix", 10)])
        self.assertEqual(set(query.call_args.kwargs["stages"]), set(self.opts.only) - {"roadmap"})
        self.assertEqual(query.call_args.args[1], "auto")
        areas.assert_not_called()

    def test_all_claimed_without_authoring_is_a_collision_not_failure(self):
        self.opts.only = ["fix"]
        with patch.object(work, "_branch_claimed_elsewhere", return_value=True):
            with self.assertRaises(ClaimCollision):
                self.run_round([row(10, "Other")])
        self.assertEqual(self.calls, [])

    def test_authoring_limit_does_not_turn_maintenance_collisions_into_long_backoff(self):
        with (
            patch.dict(os.environ, TAUCETI_MAX_OPEN_PRS="1"),
            patch.object(work, "_branch_claimed_elsewhere", return_value=True),
        ):
            with self.assertRaisesRegex(ClaimCollision, "maintenance is claimed"):
                self.run_round([row(10, "Other")])
        self.assertEqual(self.calls, [])

    def test_git_claim_precheck_handles_owner_expiry_and_failures(self):
        leases = [
            ({"owner": "peer", "expires_at": 200}, True),
            ({"owner": "test", "expires_at": 200}, False),
            ({"owner": "peer", "expires_at": 99}, False),
            ({"owner": "peer", "expires_at": "200"}, False),
            (None, False),
        ]
        import json
        import subprocess

        with (
            patch.object(work, "claims_repo", return_value="org/claims"),
            patch.object(work.time, "time", return_value=100),
        ):
            for lease, expected in leases:
                with patch.object(
                    work.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=json.dumps(lease))
                ) as git:
                    self.assertEqual(branch_claimed_elsewhere(self.w, 10), expected)
                    self.assertEqual(git.call_args.args[0][1:], ["read", "branch/10"])
                    self.assertEqual(git.call_args.kwargs["env"]["CLAIM_REPO"], "org/claims")
            for error in (OSError("offline"), subprocess.TimeoutExpired("git", 15)):
                with patch.object(work.subprocess, "run", side_effect=error):
                    self.assertFalse(branch_claimed_elsewhere(self.w, 10))

    def test_known_branch_claim_skips_dispatch_and_fresh_reads(self):
        with patch.object(work, "_branch_claimed_elsewhere", side_effect=lambda _w, pr: pr == 10):
            self.run_round([row(10, "Other"), row(20, "Topology")])
        self.assertEqual([(s, n) for s, n, *_ in self.calls], [("fix", 20)])

    def test_review_claim_hint_skips_fresh_reads_without_taking_a_claim(self):
        self.opts.only = ["review"]
        with patch.object(work, "_review_claimed_elsewhere", return_value=True):
            with self.assertRaises(ClaimCollision):
                self.run_round([row(10, "Other", author="peer", blocking=False)])
        self.assertEqual(self.calls, [])

        self.w.gh.repo = "TauCetiProject/TauCeti"
        import json

        with (
            patch.object(
                work.subprocess,
                "run",
                return_value=SimpleNamespace(
                    returncode=0, stdout=json.dumps({"owner": "peer-nonce", "expires_at": 200})
                ),
            ) as git,
            patch.object(work.time, "time", return_value=100),
            patch.object(work, "claims_repo", return_value="org/claims"),
        ):
            self.assertTrue(work._review_claimed_elsewhere(self.w, work.Candidate(10, HEAD)))
        self.assertEqual(git.call_args.args[0][1:], ["read", f"review/taucetiproject/tauceti/10/{HEAD}"])
        self.assertEqual(git.call_args.kwargs["env"]["CLAIM_REPO"], "org/claims")

    def test_lost_claim_race_refunds_every_retry_counter(self):
        self.w.claims = SimpleNamespace(begin_branch_work=lambda *args: False)
        self.w.counters.write = lambda key, value: self.counter_values.update({key: value})
        self.counter_values.update({"per-head": 1, "per-pr": 2})
        sv = work.Survey(worker_id="test")
        sv.open_prs = [PRInfo.from_json(row(10, "Other")["pr"])]
        result = work._do_fixlike(
            self.w,
            sv,
            work.Candidate(10, HEAD),
            self.opts,
            False,
            prompt_file="fix.md",
            label="fix-ci",
            charged=("per-head", "per-pr"),
        )
        self.assertIsNone(result)
        self.assertEqual(self.counter_values, {"per-head": 0, "per-pr": 1})

    def test_ci_repair_reselects_when_checkout_has_a_new_head(self):
        import subprocess

        self.w.cfg.checkout = Path(self.tmp.name) / "checkout"
        self.w.cfg.logdir = Path(self.tmp.name) / "logs"
        self.w.claims = SimpleNamespace(
            held=("branch/10", "org/claims"),
            begin_branch_work=lambda *args: True,
            stop_heartbeat=Mock(),
            release=Mock(),
        )
        self.w.counters.write = lambda key, value: self.counter_values.update({key: value})
        self.w.gh.pr_view = lambda *_: dict(headRefOid=HEAD, isDraft=False, state="OPEN", labels=[])
        sv = work.Survey(worker_id="test", me_login="science")
        sv.open_prs = [PRInfo.from_json(row(10, "Other")["pr"])]
        for label, code, checked in (("fix-ci", 0, "b" * 40), ("fix-ci", 1, ""), ("fix", 0, "b" * 40)):
            with self.subTest(label=label, code=code, checked=checked):
                self.counter_values.update({"per-head": 1, "per-pr": 2})
                self.w.claims.stop_heartbeat.reset_mock()
                self.w.claims.release.reset_mock()

                def checkout(command, code=code, checked=checked, **kwargs):
                    if command[:3] == ["gh", "pr", "checkout"]:
                        return subprocess.CompletedProcess(command, 0, "", "")
                    if command == ["git", "-C", str(self.w.cfg.checkout), "rev-parse", "HEAD"]:
                        return subprocess.CompletedProcess(command, code, checked, "")
                    self.fail(f"stale repair continued preparing a model run: {command}")

                with (
                    patch.object(work, "prepare_checkout", return_value=True),
                    patch.object(work.subprocess, "run", side_effect=checkout) as commands,
                    patch.object(work, "run_agent_host") as model,
                    patch.object(work, "_progress_snapshot", return_value=None),
                    patch.object(work, "_still_actionable", return_value=True),
                    patch.object(
                        work, "_checkout_head_branch", return_value=subprocess.CompletedProcess([], 1, "", "moved")
                    ) as head_branch,
                ):
                    result = work._do_fixlike(
                        self.w,
                        sv,
                        work.Candidate(10, HEAD),
                        self.opts,
                        False,
                        prompt_file="fix-ci.md",
                        label=label,
                        charged=("per-head", "per-pr"),
                    )
                self.assertIsNone(result)
                model.assert_not_called()
                self.assertEqual(commands.call_count, 2)
                self.assertEqual(head_branch.call_count, 0 if code else 1)
                self.w.claims.stop_heartbeat.assert_called_once_with()
                self.w.claims.release.assert_called_once_with()
                self.assertEqual(self.counter_values, {"per-head": 0, "per-pr": 1})

    def test_repair_continues_from_the_head_branch_when_the_pull_ref_is_behind(self):
        import subprocess

        class Prepared(Exception):
            """The round went on to prepare its model run."""

        self.w.cfg.checkout = Path(self.tmp.name) / "checkout"
        self.w.cfg.logdir = Path(self.tmp.name) / "logs"
        self.w.claims = SimpleNamespace(
            held=("branch/10", "org/claims"),
            begin_branch_work=lambda *args: True,
            stop_heartbeat=Mock(),
            release=Mock(),
        )
        self.w.counters.write = lambda key, value: self.counter_values.update({key: value})
        self.w.gh.pr_view = lambda *_: dict(headRefOid=HEAD, isDraft=False, state="OPEN", labels=[])
        self.w.gh.rebase_request_body = lambda *_: ""
        sv = work.Survey(worker_id="test", me_login="science")
        sv.open_prs = [PRInfo.from_json(row(10, "Other")["pr"])]

        def commands(command, **kwargs):
            if command[:3] == ["gh", "pr", "checkout"]:
                return subprocess.CompletedProcess(command, 0, "", "")
            if command == ["git", "-C", str(self.w.cfg.checkout), "rev-parse", "HEAD"]:
                return subprocess.CompletedProcess(command, 0, "b" * 40, "")
            return subprocess.CompletedProcess(command, 1, "", "")

        for label in ("fix", "rebase", "fix-ci"):
            with (
                self.subTest(label=label),
                patch.dict("os.environ"),
                patch.object(work, "prepare_checkout", return_value=True),
                patch.object(work.subprocess, "run", side_effect=commands),
                patch.object(work, "_progress_snapshot", return_value=None),
                patch.object(work, "_still_actionable", return_value=True),
                patch("tauceti_worker.live_use.rev", side_effect=Prepared),
                patch.object(
                    work, "_checkout_head_branch", return_value=subprocess.CompletedProcess([], 0, "", "")
                ) as head_branch,
            ):
                with self.assertRaises(Prepared):
                    work._do_fixlike(
                        self.w,
                        sv,
                        work.Candidate(10, HEAD),
                        self.opts,
                        False,
                        prompt_file="fix-ci.md",
                        label=label,
                        charged=("per-head", "per-pr"),
                    )
                self.assertEqual(head_branch.call_args.args[2], HEAD)
                self.assertEqual(work.os.environ["TAUCETI_PUSH_EXPECT"], HEAD)

    def test_global_review_before_area_choice(self):
        _, _, areas = self.run_round([row(40, "Other", author="peer", blocking=False)])
        self.assertEqual(self.calls[0][:2], ("review", 40))
        areas.assert_not_called()

    def test_contest_reaction_is_checked_only_at_dispatch(self):
        _, _, areas = self.run_round([row(40, "Other", author="peer", contest={"id": 123, "rubric": "reuse"})])
        self.assertEqual(self.calls[0][:2], ("review", 40))
        areas.assert_not_called()

    def test_conflicting_pr_needs_no_comment_fetch(self):
        _, _, areas = self.run_round([row(5, "Other", complete=False, mergeable="CONFLICTING")])
        self.assertEqual(self.calls[0][:2], ("rebase", 5))
        areas.assert_not_called()

    def test_reserved_fleet_slot_uses_area_cascade_and_shared_backpressure(self):
        with (
            patch("tauceti_worker.fleet_capacity.roadmap_focus", return_value=["NewArea"]) as focus,
            patch.dict(os.environ, TAUCETI_MAX_OPEN_PRS="2"),
        ):
            _, query, areas = self.run_round([row(10, "Other"), row(20, "NewArea")])
            self.assertEqual(self.calls[0][:2], ("fix", 20))
            self.assertEqual(query.call_args.args[1], "NewArea")
            areas.assert_called_once_with(self.w.gh)
            focus.assert_called_once_with(self.w.cfg.wid)
            # Focus cannot exceed the shared account limit; useful global work
            # replaces an otherwise idle focused round when authoring is capped.
            focus.reset_mock()
            _, query, _ = self.run_round([row(10, "Other"), row(30, "Other")])
            self.assertEqual(self.calls[0][:2], ("fix", 10))
            self.assertEqual(query.call_args.args[1], "auto")
            focus.assert_called_once_with(self.w.cfg.wid)
            # Below the shared limit, new authoring remains in the focus area.
            self.run_round([], author_count=1)
            self.assertEqual(self.calls, [("roadmap", 0, "NewArea", "NewArea")])

    def test_focused_round_is_reported_for_fleet_status(self):
        def reported(runtime):
            return [c.kwargs["roadmap_focus"] for c in runtime.call_args_list if "roadmap_focus" in c.kwargs]

        with (
            patch("tauceti_worker.fleet_capacity.roadmap_focus", return_value=["NewArea"]),
            patch.dict(os.environ, TAUCETI_MAX_OPEN_PRS="2"),
            patch.object(work, "report_runtime") as runtime,
        ):
            self.run_round([row(10, "Other"), row(20, "NewArea")])
            self.assertEqual(reported(runtime), ["NewArea"])
            # A capped focus slot that falls back to global work is no longer focused.
            runtime.reset_mock()
            self.run_round([row(10, "Other"), row(30, "Other")])
            self.assertEqual(reported(runtime), ["NewArea", None])
        with (
            patch("tauceti_worker.fleet_capacity.roadmap_focus", return_value=[]),
            patch.object(work, "report_runtime") as runtime,
        ):
            self.run_round([row(10, "Other")])
            self.assertEqual(reported(runtime), [None])

    def test_missing_or_skipped_focus_keeps_global_maintenance(self):
        for focused, skip in ((["RemovedArea"], ""), (["NewArea"], "NewArea")):
            with (
                patch("tauceti_worker.fleet_capacity.roadmap_focus", return_value=focused),
                patch.dict(os.environ, TAUCETI_ROADMAP_SKIP=skip),
            ):
                _, query, _ = self.run_round([row(10, "Other")])
                self.assertEqual(self.calls[0][:2], ("fix", 10))
                self.assertEqual(query.call_args.args[1], "auto")

    def test_fractional_miss_is_not_drawn_again_when_authoring(self):
        with patch("tauceti_worker.fleet_capacity.roadmap_focus", side_effect=[[], ["NewArea"]]) as focus:
            self.run_round([])
            self.assertEqual(self.calls, [("roadmap", 0, "NewArea", "NewArea")])
            focus.assert_called_once_with(self.w.cfg.wid)

    def test_fleet_focus_keeps_explicit_area_and_pr_overrides(self):
        with patch("tauceti_worker.fleet_capacity.roadmap_focus", return_value=["NewArea"]) as focus:
            with patch.object(work, "roadmap_only", return_value="Topology"):
                self.run_round([row(10, "Other"), row(20, "Topology")])
                self.assertEqual(self.calls[0][:2], ("fix", 20))
            self.opts.prs = (10,)
            self.run_round([row(10, "Other"), row(20, "NewArea")])
            self.assertEqual(self.calls[0][:2], ("fix", 10))
            focus.assert_not_called()

    def test_new_authoring_selects_area_last(self):
        _, query, areas = self.run_round([])
        self.assertEqual(self.calls, [("roadmap", 0, "NewArea", "NewArea")])
        self.assertEqual(set(query.call_args.kwargs["stages"]), set(self.opts.only) - {"roadmap"})
        areas.assert_called_once_with(self.w.gh)

    def test_incomplete_cache_dispatches_review_without_global_history_reads(self):
        self.run_round([row(10, "Other", complete=False)])
        self.assertEqual(self.calls[0][:2], ("review", 10))

    def test_incomplete_cache_dispatches_author_repair(self):
        pr = row(10, "Other", complete=False)
        pr["pr"]["labels"].append({"name": "awaiting-author"})
        self.run_round([pr])
        self.assertEqual(self.calls[0][:2], ("fix", 10))

    def test_partial_history_never_prevents_authoring_when_work_is_claimed(self):
        self.run_round([row(10, "Other", complete=False)], lambda stage, c: 0 if stage == "roadmap" else None)
        self.assertEqual([s for s, *_ in self.calls], ["review", "roadmap"])

    def test_partial_history_preserves_authoring_backpressure_but_not_maintenance(self):
        with patch.dict(os.environ, TAUCETI_MAX_OPEN_PRS="1"):
            self.run_round([row(10, "Other", complete=False)])
        self.assertEqual(self.calls[0][:2], ("review", 10))

    def test_partial_history_does_not_bypass_authoring_limit(self):
        with patch.dict(os.environ, TAUCETI_MAX_OPEN_PRS="1"):
            with self.assertRaisesRegex(NoProgress, "backpressure"):
                self.run_round([row(10, "Other", complete=False)], lambda stage, c: None)
        self.assertEqual([s for s, *_ in self.calls], ["review"])

    def test_previous_reviewer_preference_does_not_idle_capped_workers(self):
        from tauceti_worker.survey import Candidate

        deferred = Candidate(10, HEAD, "review preferred elsewhere")
        with (
            patch.dict(os.environ, TAUCETI_MAX_OPEN_PRS="1"),
            patch.object(work, "prioritize_review_candidates", return_value=([], [deferred])),
        ):
            self.run_round([row(10, "Other", author="peer", blocking=False)])
        self.assertEqual(self.calls[0][:2], ("review", 10))

    def test_partial_history_can_launch_without_fetching_history_before_agent(self):
        from tauceti_worker.survey import Candidate, Survey

        c = Candidate(10, HEAD, partial_history=True)
        self.w.gh.pr_view = lambda *a: dict(headRefOid=HEAD, isDraft=False, state="OPEN", labels=[])
        with patch.object(self.w.rs, "gh_meta", side_effect=AssertionError("pre-agent history read")):
            self.assertTrue(work._still_actionable("review", self.w, Survey("test"), c))
        with patch.object(self.w.rs, "gh_meta", return_value=SimpleNamespace(data={}, provenance="fetch_failed")):
            self.assertTrue(work._still_actionable("fix", self.w, Survey("test"), c))

    def test_fix_reconciles_after_claim_and_skips_before_checkout(self):
        from tauceti_worker import github_transport as transport

        claimed = []
        self.w.claims = SimpleNamespace(
            held=("branch/10", "org/claims"),
            begin_branch_work=lambda *args: claimed.append(True) or True,
            stop_heartbeat=Mock(),
            release=Mock(),
        )
        self.counter_values["attempt"] = 1
        self.w.counters.write = lambda key, value: self.counter_values.update({key: value})

        def progress(_):
            self.assertTrue(claimed)
            self.assertTrue(transport.direct_reads())
            return dict(head="b" * 40, state="OPEN", isDraft=False, labels=[], ncomments=0)

        self.w.gh.pr_progress_state = progress
        sv = work.Survey(worker_id="test", me_login="science")
        sv.open_prs = [PRInfo.from_json(row(10, "Other")["pr"])]
        with patch.object(work, "prepare_checkout") as checkout, patch.object(work, "run_agent_host") as model:
            self.assertIsNone(
                work._do_fixlike(
                    self.w,
                    sv,
                    work.Candidate(10, HEAD),
                    self.opts,
                    False,
                    prompt_file="fix.md",
                    label="fix",
                    charged=("attempt",),
                )
            )
        checkout.assert_not_called()
        model.assert_not_called()
        self.w.claims.release.assert_called_once()
        self.assertEqual(self.counter_values["attempt"], 0)
        self.assertEqual(sv.open_prs[0].head_oid, HEAD)
        # Unknown optional observations must reach normal preparation, not a wait.
        with (
            patch.object(work, "_progress_snapshot", return_value=None),
            patch.object(self.w.gh, "pr_view", return_value=None, create=True),
            patch.object(work, "scope_policy", side_effect=RuntimeError("normal preparation")),
            self.assertRaisesRegex(RuntimeError, "normal preparation"),
        ):
            work._do_fixlike(self.w, sv, work.Candidate(10, HEAD), self.opts, False, prompt_file="fix.md", label="fix")

    def test_fix_policy_uses_live_labels_and_retains_survey_on_incomplete_read(self):
        sv = work.Survey(worker_id="test", me_login="science")
        p = PRInfo.from_json(row(10, "Other")["pr"])
        p = work.replace(p, labels=["full-lint"])
        sv.open_prs = [p]
        self.w.claims.begin_branch_work = lambda *args: True
        for label in ("fix", "rebase"):
            for live, expected in (
                (dict(head=HEAD, state="OPEN", isDraft=False, labels=[dict(name="full-lint")]), ["full-lint"]),
                (dict(head=HEAD, state="OPEN", isDraft=False, labels=[]), []),
                (None, ["full-lint"]),
            ):
                with (
                    patch.object(work, "_progress_snapshot", return_value=live),
                    patch.object(self.w.gh, "pr_view", return_value=None, create=True),
                    patch.object(work, "scope_policy", side_effect=RuntimeError("policy observed")) as policy,
                    self.assertRaisesRegex(RuntimeError, "policy observed"),
                ):
                    work._do_fixlike(
                        self.w, sv, work.Candidate(10, HEAD), self.opts, False, prompt_file="fix.md", label=label
                    )
                self.assertEqual(policy.call_args.args[0], expected)

    def test_dispatch_host_rebase_reads_progress_once_after_claim(self):
        self.opts.work_model = "claude"
        sv = work.Survey(worker_id="test", me_login="science")
        sv.open_prs = [PRInfo.from_json(row(10, "Other")["pr"])]
        self.w.cfg.checkout = Path(self.tmp.name) / "checkout"
        self.w.counters.incr = lambda key: self.counter_values.update({key: 1})
        claimed = []
        self.w.claims.begin_branch_work = lambda *args: claimed.append(True) or True

        def snapshot(*args):
            self.assertTrue(claimed, "dispatch must leave the baseline read to the claimed stage")
            return dict(head=HEAD, state="OPEN", isDraft=False, labels=[])

        with (
            patch.object(work, "_still_actionable", return_value=True),
            patch.object(work, "_host_agent_binary", return_value=None),
            patch.object(work, "_check_stage_read_quota"),
            patch.object(work, "_checkout_head", return_value=HEAD),
            patch.object(work, "_progress_snapshot", side_effect=snapshot) as progress,
            patch("tauceti_worker.claude_api.api_mode", return_value=False),
            patch("tauceti_worker.claude_api.api_context", side_effect=lambda *a, **kw: contextlib.nullcontext()),
            patch.object(work, "scope_policy", side_effect=RuntimeError("preparation reached")),
            self.assertRaisesRegex(RuntimeError, "preparation reached"),
        ):
            work.dispatch("rebase", self.w, sv, work.Candidate(10, HEAD, rebase_budget_key="rebase-test"), self.opts)
        progress.assert_called_once()

    def test_stale_fix_never_reaches_paid_provider_probes(self):
        self.opts.work_model = "claude"
        self.w.gh.pr_view = lambda *_: dict(headRefOid="b" * 40, isDraft=False, state="OPEN", labels=[])
        sv = work.Survey(worker_id="test", me_login="science")
        sv.open_prs = [PRInfo.from_json(row(10, "Other")["pr"])]
        with (
            patch("tauceti_worker.github_outbox.pending_for", return_value=False),
            patch.object(work, "_host_agent_binary", return_value=None),
            patch.object(work, "resolve_codex_model_access") as entitlement,
            patch("tauceti_worker.fleet_capacity.admission_reason") as admission,
        ):
            self.assertIsNone(work.dispatch("fix", self.w, sv, work.Candidate(10, HEAD), self.opts))
        entitlement.assert_not_called()
        admission.assert_not_called()

    def test_partial_fix_sees_current_reply_instead_of_repeating_it(self):
        from tauceti_worker import github_transport as transport

        self.w.gh.pr_view = lambda *a: dict(headRefOid=HEAD, isDraft=False, state="OPEN", labels=[])

        def meta(*args, **kwargs):
            self.assertTrue(transport.direct_reads())
            return SimpleNamespace(data={"head_sha": HEAD, "replies_through": 1}, provenance="fresh")

        sv = work.Survey(worker_id="test", me_login="science")
        sv.open_prs = [PRInfo.from_json(row(10, "Other")["pr"])]
        with (
            patch.object(self.w.rs, "gh_meta", side_effect=meta),
            patch.object(self.w.rs, "ledger_blocking", return_value=True),
            patch.object(self.w.rs, "newest_contest_reply", return_value={"id": 2}),
        ):
            self.assertFalse(work._still_actionable("fix", self.w, sv, work.Candidate(10, HEAD, partial_history=True)))
        self.counter_values[f"fix-10-{HEAD[:12]}"] = 2
        sv.open_prs = [PRInfo.from_json(row(10, "Other", author="peer")["pr"])]
        with (
            patch.object(self.w.rs, "gh_meta", side_effect=meta),
            patch.object(self.w.rs, "ledger_blocking", return_value=True),
            patch.object(self.w.rs, "newest_contest_reply", return_value=None),
        ):
            self.assertTrue(work._still_actionable("fix", self.w, sv, work.Candidate(10, HEAD)))
            self.counter_values[f"fix-10-{HEAD[:12]}"] = 3
            self.assertFalse(work._still_actionable("fix", self.w, sv, work.Candidate(10, HEAD)))

    def test_cold_service_outage_uses_only_shared_inventory_not_per_pr_histories(self):
        with (
            patch("tauceti_worker.github_state.read_survey", return_value=(False, None)),
            patch.object(self.w.gh, "open_prs", return_value=[row(10, "Other")["pr"]]) as inventory,
            patch.object(work, "dispatch", return_value=0) as dispatch,
        ):
            run_round(self.w, self.opts)
        inventory.assert_called_once()
        self.assertEqual(dispatch.call_args.args[:1], ("review",))
        self.assertEqual(dispatch.call_args.args[3].pr, 10)

    def test_explicit_roadmap_is_preserved(self):
        with patch.object(work, "roadmap_only", return_value="Topology"):
            _, query, areas = self.run_round([row(10, "Other"), row(20, "Topology")])
        self.assertEqual(self.calls[0][:2], ("fix", 20))
        self.assertEqual(query.call_args.args[1], "Topology")
        self.assertIn("fix", query.call_args.kwargs["stages"])
        areas.assert_not_called()

    def test_explicit_pr_overrides_roadmap_without_authoring(self):
        self.opts.prs = (10,)
        with patch.object(work, "roadmap_only", return_value="Topology"):
            _, query, areas = self.run_round([row(10, "Other"), row(20, "Topology")])
        self.assertEqual(self.calls[0][:2], ("fix", 10))
        self.assertEqual(query.call_args.kwargs["numbers"], (10,))
        areas.assert_not_called()

    def test_skipped_roadmap_remains_excluded(self):
        with patch.dict(os.environ, {"TAUCETI_ROADMAP_SKIP": "Topology"}):
            self.run_round([row(10, "Topology"), row(20, "Other")])
        self.assertEqual(self.calls[0][:2], ("fix", 20))

    def test_missing_cache_predictor_offers_review(self):
        survey = importlib.import_module("tauceti_worker.survey")
        with patch("tauceti_worker.github_state.read_survey", return_value=(True, [row(10, "Other", complete=False)])):
            result = survey.survey(
                self.w.cfg,
                self.w.gh,
                self.w.rs,
                self.w.counters,
                stages=["fix", "review"],
                selected_roadmap="auto",
                cached_only=True,
            )
        self.assertEqual(result.discovery_gaps, 1)
        self.assertEqual(result.discovery_gap_prs, [10])
        self.assertEqual(result.next_auto_stage, "review")

    def test_recent_unchanged_engine_result_suppresses_partial_history_review(self):
        survey = importlib.import_module("tauceti_worker.survey")
        for recorded, offered in ((HEAD, False), ("b" * 40, True)):
            self.w.counters.unchanged_review_recent = lambda pr, head, recorded=recorded: head == recorded
            with patch(
                "tauceti_worker.github_state.read_survey", return_value=(True, [row(10, "Other", complete=False)])
            ):
                result = survey.survey(
                    self.w.cfg,
                    self.w.gh,
                    self.w.rs,
                    self.w.counters,
                    stages=["review"],
                    selected_roadmap="auto",
                    cached_only=True,
                )
            self.assertEqual([c.pr for c in result.reviewable.actionable] == [10], offered)

    def review_survey(self, rows):
        return [(c.pr, c.contest, c.contest_reply_id) for c in self.review_candidates(rows)]

    def review_candidates(self, rows):
        survey = importlib.import_module("tauceti_worker.survey")
        with patch("tauceti_worker.github_state.read_survey", return_value=(True, rows)):
            result = survey.survey(
                self.w.cfg,
                self.w.gh,
                ReviewState(self.w.cfg, self.w.gh),
                self.w.counters,
                stages=["review"],
                selected_roadmap="auto",
                cached_only=True,
            )
        return result.reviewable.actionable

    def test_contest_reply_is_found_before_the_unchanged_skips(self):
        # An unchanged record says only that the head needs no review. A contest reply on that head,
        # newer than the record, is still offered, whether this worker or a peer on the host made the
        # record and whether or not the history is complete. Without one the head stays skipped, with
        # no upstream read.
        peer_claims = importlib.import_module("tauceti_worker.peer_claims")
        recorded_at = 1_800_000_000

        def contest(reply_id, at):
            stamp = __import__("datetime").datetime.fromtimestamp(at, __import__("datetime").timezone.utc)
            return {"id": reply_id, "rubric": "reuse", "created_at": stamp.strftime("%Y-%m-%dT%H:%M:%SZ")}

        def partial(r, *, issue=False, review=True):
            r["review"]["issue_complete"] = issue
            r["review"]["review_complete"] = review
            return r

        def watermark(r, through):
            r["review"]["meta"]["replies_through"] = through
            return r

        fresh, old = contest(901, recorded_at + 600), contest(900, recorded_at - 600)
        cases = [
            ("no contest", row(10, "Other", blocking=False), []),
            ("complete history", row(10, "Other", blocking=False, contest=fresh), [(10, "reuse", 901)]),
            # Without a watermark only the record's time says whether the reply was there before.
            ("complete history, no watermark, old reply", row(10, "Other", contest=old), []),
            # A watermark is exact, whatever the record's time.
            (
                "complete history, old reply past watermark",
                watermark(row(10, "Other", contest=old), 899),
                [(10, "reuse", 900)],
            ),
            ("complete history, reply answered", watermark(row(10, "Other", contest=fresh), 901), []),
            ("partial history, new reply", partial(row(10, "Other", contest=fresh)), [(10, "reuse", 901)]),
            (
                "partial review comments, new reply",
                partial(row(10, "Other", contest=fresh), issue=True, review=False),
                [(10, "reuse", 901)],
            ),
            ("partial history, old reply", partial(row(10, "Other", contest=old)), []),
            ("partial history, no reply", partial(row(10, "Other")), []),
        ]
        for owner in ("worker", "host"):
            for name, r, expected in cases:
                with self.subTest(owner=owner, case=name), tempfile.TemporaryDirectory() as shared:
                    env = {"TAUCETI_GITHUB_SHARED_DIR": shared}
                    with patch.dict(os.environ, env), patch("time.time", return_value=recorded_at + 1200):
                        if owner == "worker":
                            self.w.counters.unchanged_review_recent = lambda pr, head: head == HEAD
                            self.w.counters.unchanged_review_at = lambda pr, head: float(recorded_at)
                        else:
                            self.w.counters.unchanged_review_recent = lambda pr, head: False
                            peer_claims.note_unchanged_review("org/repo", 10, HEAD, now=recorded_at)
                        self.assertEqual(self.review_survey([r]), expected)

    def waiting_author(
        self,
        *,
        issue=True,
        head=HEAD,
        through=899,
        state="blocking_request",
        reply=900,
        label="awaiting-author",
        also=None,
    ):
        """An awaiting-author PR whose review comments are not all mirrored, with a contest reply found."""
        contest = {"id": reply, "rubric": "reuse", "created_at": "2027-01-15T07:50:00Z"} if reply else None
        r = row(10, "Other", contest=contest)
        r["pr"]["labels"] += [{"name": name} for name in (label, also) if name]
        r["review"].update(issue_complete=issue, review_complete=False, meta_author="reviewer")
        r["review"]["meta"].update(
            head_sha=head, replies_through=through, states={"reuse": state}, submitted_by="reviewer"
        )
        return r

    def test_an_unanswered_contest_is_offered_while_review_comments_are_incomplete(self):
        # The author's worker waits for the answer and awaiting-author keeps the PR out of the partial
        # history fallback, so without this offer nobody acts. Discovery makes no upstream read.
        offered = [(10, "reuse", 900)]
        for name, r, expected in (
            ("unanswered reply", self.waiting_author(), offered),
            ("no reply answered yet", self.waiting_author(through=0), offered),
            ("answered reply", self.waiting_author(through=900), []),
            ("no watermark", self.waiting_author(through=None), []),
            ("no reply found", self.waiting_author(reply=None), []),
            ("scoreboard for another head", self.waiting_author(head="b" * 40), []),
            ("review not completed at this head", self.waiting_author(state="error"), []),
            ("incomplete comment history", self.waiting_author(issue=False), []),
            ("already approved", self.waiting_author(label="ready-to-merge"), []),
            ("both labels", self.waiting_author(also="ready-to-merge"), offered),
        ):
            with self.subTest(name):
                self.assertEqual(self.review_survey([r]), expected)

        # Only a counted reviewer's scoreboard says what was answered.
        board = (
            '<!--tauceti-scoreboard--> <!--tauceti-meta:v1 {"head_sha": "%s", "states": {"reuse": '
            '"blocking_request"}, "replies_through": 899}-->' % HEAD
        )
        self.w.gh.issue_comments = lambda pr: [{"id": "1", "body": board, "user": {"login": "outsider"}}]
        for author, expected in (("reviewer", offered), ("outsider", [])):
            r = self.waiting_author()
            r["review"]["meta_author"] = author
            with self.subTest(author=author), patch.dict(os.environ, TAUCETI_SCOREBOARD_SIGNERS="reviewer"):
                self.assertEqual(self.review_survey([r]), expected)

        # The contest caps hold.
        survey = importlib.import_module("tauceti_worker.survey")
        for key, cap in (
            ("review-contest-10", survey.MAX_REVIEW_CONTESTS),
            ("review-contest-10-reuse", survey.MAX_REVIEW_CONTESTS_PER_RUBRIC),
        ):
            for count, expected in ((cap - 1, offered), (cap, [])):
                self.counter_values = {key: count}
                with self.subTest(key=key, count=count):
                    self.assertEqual(self.review_survey([self.waiting_author()]), expected)

    @contextlib.contextmanager
    def partial_contest(self):
        """The real survey, dispatch check and review round for `waiting_author`, around a stub engine.

        `state` holds the mirrored scoreboard's `replies_through` and GitHub's review comments."""
        from tauceti_worker import activity
        from tauceti_worker import github_transport as transport
        from tauceti_worker.github import GitHub
        from tauceti_worker.survey import Counters

        thread = {"id": 800, "node_id": "a", "body": "<!--tauceti-rubric:reuse-->"}
        reply = {"id": 900, "node_id": "b", "in_reply_to_id": 800, "body": "No.", "created_at": "2027-01-15T07:50:00Z"}
        state = SimpleNamespace(through=899, comments=[thread, reply], engine_runs=0)

        def mirror(repo, operation, **args):
            # As github_state.read: a direct context bypasses it, and incomplete comments are unavailable.
            if transport.direct_reads() or operation != "issue_comments":
                return False, None
            meta = {"head_sha": HEAD, "states": {"reuse": "blocking_request"}, "replies_through": state.through}
            return True, [{"id": "1", "body": f"<!--tauceti-scoreboard--> <!--tauceti-meta:v1 {json.dumps(meta)}-->"}]

        def engine(command, log, *args, **kwargs):
            state.engine_runs += 1
            result = log.parent / "review-results" / (log.stem + ".json")
            result.write_text(json.dumps({"head_sha": HEAD, "changed": False}))
            return 0

        gh = GitHub("org/repo")
        gh.pr_view = lambda *a: dict(headRefOid=HEAD, isDraft=False, state="OPEN", labels=[])
        gh._issue_comments = lambda pr: self.fail("the mirrored issue comments are complete")
        gh._review_comments = lambda pr: state.comments
        gh.fresh_claim_age = lambda *_: None
        gh.add_reaction = gh.remove_reaction = lambda *_: True
        self.w.gh, self.w.counters = gh, Counters(self.w.cfg)
        self.w.rs = ReviewState(self.w.cfg, gh)
        self.w.cfg.logdir = self.w.cfg.state
        with (
            tempfile.TemporaryDirectory() as shared,
            patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=shared),
            patch("time.time", return_value=1_800_000_000) as clock,
            patch("tauceti_worker.github_state.read", side_effect=mirror),
            patch("tauceti_worker.review_runtime.resolve", return_value=ReviewRuntime(Path(shared), "fixture")),
            patch.object(work, "run_to_logfile", side_effect=engine),
            patch.object(work, "me", return_value="tester"),
            patch.object(activity, "emit"),
        ):
            state.clock = clock
            yield state

    def test_a_contest_found_in_partial_history_is_checked_at_dispatch(self):
        from tauceti_worker.survey import Survey

        with self.partial_contest() as state:
            (contest,) = self.review_candidates([self.waiting_author()])
            self.assertEqual((contest.contest, contest.contest_reply_id), ("reuse", 900))
            # An ordinary contest: `partial_history` would skip the checks below.
            self.assertFalse(contest.partial_history)
            self.assertEqual(contest.preferred_reviewer, "reviewer")
            thread, reply = state.comments
            for name, comments, expected in (
                ("unanswered", [thread, reply], True),
                ("deleted", [thread], False),
                ("replaced by a newer reply", [thread, reply, {**reply, "id": 901}], False),
            ):
                state.comments = comments
                with self.subTest(name):
                    self.assertEqual(work._still_actionable("review", self.w, Survey("test"), contest), expected)

    def test_a_stale_scoreboard_cannot_repeat_a_contest_found_in_partial_history(self):
        # GitHub's scoreboard already answers the reply; the survey saw an older one. Dispatch reads the
        # mirror too. While that is still stale, the engine finds the verdict published; once it has
        # caught up, dispatch does. Either way the real code records it and the reply is not offered again.
        from tauceti_worker.survey import UNCHANGED_REVIEW_TTL, Survey

        for name, at_dispatch, engine_runs in (("mirror still stale", 899, 1), ("mirror caught up", 900, 0)):
            with self.subTest(name), self.partial_contest() as state:
                (contest,) = self.review_candidates([self.waiting_author()])
                state.through = at_dispatch
                if work._still_actionable("review", self.w, Survey("test"), contest):
                    self.assertIsNone(work.do_review(self.w, None, contest, self.opts, False))
                self.assertEqual(state.engine_runs, engine_runs)
                self.assertEqual(self.w.counters.read("review-contest-10"), 0)
                started = state.clock.return_value
                state.clock.return_value = started + UNCHANGED_REVIEW_TTL - 60
                self.assertEqual(self.review_survey([self.waiting_author()]), [])
                # A peer on the host has only the shared record.
                (self.w.cfg.state / "review-unchanged-10.json").unlink()
                self.assertEqual(self.review_survey([self.waiting_author()]), [])
                state.clock.return_value = started + UNCHANGED_REVIEW_TTL + 60
                self.assertEqual(self.review_survey([self.waiting_author()]), [(10, "reuse", 900)])

    def test_disabled_maintenance_remains_disabled(self):
        self.opts.only = ["roadmap"]
        self.run_round([row(10, "Other", complete=False)])
        self.assertEqual(self.calls[0][:2], ("roadmap", 0))


if __name__ == "__main__":
    unittest.main()
