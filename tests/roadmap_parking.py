#!/usr/bin/env python3
"""A finished roadmap commit blocked by a local source guard is parked, then resumed once it passes.

Pins tauceti_worker/roadmap_parking.py and its use in work_units.do_roadmap:

  1. `capture` keeps a commit only when its agent asked (handoff body), it is one library-only
     commit on the round's base with one target marker, and the `sources` guard fails citing only
     files the commit does not change. Every other shape is refused with a reason.
  2. `candidates` retires expired and exhausted records to `expired/` (never deleting them) and
     rechecks a still-blocked record at most once per RECHECK_S.
  3. `resume_parked_roadmap` launches nothing unless the target is not open or landed, the patch
     applies to current main, the guard now passes and the claim is free; otherwise the checkout
     is back on the prepared base.
  4. `settle` drops a record whose branch was published and retires one out of attempts.
  5. do_roadmap launches the resume prompt for an eligible record, offers parking in ordinary
     host rounds, and captures a request after a round that published nothing.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import importlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tauceti_worker import roadmap_parking as rp  # noqa: E402
from tauceti_worker.config import Die  # noqa: E402
from tauceti_worker.constants import TAUCETI  # noqa: E402
from tauceti_worker.survey import Candidate  # noqa: E402

work = importlib.import_module("tauceti_worker.work_units")
github = importlib.import_module("tauceti_worker.github")

WID = "worker1"
GUARD_FILE = "TauCeti/Algebra/Lie/FullCartan.lean"
NEW_FILE = "TauCeti/Algebra/Chevalley/BigCell.lean"
MARKER = '<!--tauceti-target:v1 {"focus":"ChevalleyGroups","id":"big-cell-multiplication"}-->'
BODY = f"This PR embeds ordered big-cell products.\n\nRoadmap: ChevalleyGroups\n{MARKER}\n\n🤖 Prepared with Codex\n"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
}


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True, env={**os.environ, **GIT_ENV}
    ).stdout.strip()


def guard(*cited, rc=1):
    """A fake `sources` run: exit `rc`, citing each path the way check_source_options does."""
    out = "".join(f"{p}:15: forbidden library source token(s): set_option\n" for p in cited)
    return Mock(return_value=SimpleNamespace(returncode=rc, stdout="scope: scoped\n" + out, stderr=""))


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="roadmap-parking-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "state"
        self.co = self.root / "checkout"
        env = patch.dict(os.environ, GIT_ENV)
        env.start()
        self.addCleanup(env.stop)
        (self.co / "TauCeti/Algebra/Lie").mkdir(parents=True)
        git(self.root, "init", "-q", "-b", "main", str(self.co))
        (self.co / GUARD_FILE).write_text("set_option doc.verso true\n")
        git(self.co, "add", "-A")
        git(self.co, "commit", "-qm", "base")
        self.base = git(self.co, "rev-parse", "HEAD")

    def author(self, path=NEW_FILE, text="theorem x : True := trivial\n", branch=f"roadmap/big-cell-{WID}"):
        git(self.co, "checkout", "-q", "-b", branch)
        (self.co / path).parent.mkdir(parents=True, exist_ok=True)
        (self.co / path).write_text(text)
        git(self.co, "add", "-A")
        git(self.co, "commit", "-qm", "feat: big cell")
        return git(self.co, "rev-parse", "HEAD")

    def request(self, body=BODY):
        handoff = rp.reset_handoff(self.state)
        (handoff / "body.md").write_text(body)
        (handoff / "reason.txt").write_text("sources guard rejects set_option doc.verso true on main\n")

    def capture(self, runner=None):
        cited = (self.co / GUARD_FILE).resolve().as_posix()
        runner = runner or Mock(
            return_value=SimpleNamespace(
                returncode=1, stdout=f"{cited}:15: forbidden library source token(s)\n", stderr=""
            )
        )
        return rp.capture(
            self.state, self.co, self.base, wid=WID, area="CFSGStatement", repository=TAUCETI, runner=runner
        )

    def park(self):
        self.author()
        self.request()
        parked, why = self.capture()
        self.assertIsNotNone(parked, why)
        git(self.co, "checkout", "-q", "-f", "main")
        return parked


class Capture(Fixture):
    def test_keeps_a_blocked_commit_with_its_body_and_patch(self):
        head = self.author()
        self.request()
        parked, why = self.capture()
        self.assertIsNotNone(parked, why)
        r = parked.record
        self.assertEqual(
            (r["focus"], r["id"], r["head"], r["base"]), ("ChevalleyGroups", "big-cell-multiplication", head, self.base)
        )
        self.assertEqual(r["blocked_by"]["cited"], [GUARD_FILE])
        self.assertEqual(r["changed"], [NEW_FILE])
        self.assertEqual(r["launches"], 0)
        self.assertEqual(parked.body.read_text(), BODY)
        self.assertIn(f"+++ b/{NEW_FILE}", parked.patch.read_text())
        self.assertIn("doc.verso", r["reason"])
        self.assertFalse(rp.handoff_dir(self.state).exists(), "a request is consumed once")

    def test_without_a_request_nothing_is_parked_or_run(self):
        self.author()
        runner = guard(GUARD_FILE)
        self.assertEqual(self.capture(runner), (None, "no parking request"))
        runner.assert_not_called()

    def refused(self, fragment, runner=None):
        parked, why = self.capture(runner)
        self.assertIsNone(parked)
        self.assertIn(fragment, why)
        self.assertFalse((rp.root(self.state) / "parked").exists() and any((rp.root(self.state) / "parked").iterdir()))

    def test_refuses_a_guard_finding_in_the_commits_own_files(self):
        self.author()
        self.request()
        self.refused("cites files this commit changes", guard(NEW_FILE))

    def test_refuses_when_the_guard_passes_or_cannot_run_or_names_nothing(self):
        self.author()
        for runner, fragment in (
            (guard(rc=0), "guard passes"),
            (guard(GUARD_FILE, rc=75), "could not run"),
            (guard(rc=1), "without naming a library file"),
        ):
            self.request()
            self.refused(fragment, runner)

    def test_non_ascii_paths_compare_unquoted(self):
        self.author(path="TauCeti/Algebra/Chevalley/Größe.lean")
        self.request()
        self.refused("cites files this commit changes", guard("TauCeti/Algebra/Chevalley/Größe.lean"))
        self.request()
        parked, why = self.capture()
        self.assertIsNotNone(parked, why)
        self.assertEqual(parked.record["changed"], ["TauCeti/Algebra/Chevalley/Größe.lean"])

    def test_refuses_mixed_or_unexpected_guard_output(self):
        self.author()
        mixed = Mock(
            return_value=SimpleNamespace(
                returncode=1, stdout=f"{GUARD_FILE}:15: forbidden\nTraceback (most recent call last):\n", stderr=""
            )
        )
        self.request()
        self.refused("something other than library-file findings", mixed)
        self.request()
        self.refused("not tracked library files on the base", guard("TauCeti/Ghost.lean"))

    def test_refuses_other_shapes(self):
        self.author(branch="roadmap/big-cell-worker9")
        self.request()
        self.refused("not this worker's")
        git(self.co, "checkout", "-q", "-b", f"roadmap/two-{WID}")
        (self.co / "TauCeti/Second.lean").write_text("-- second\n")
        git(self.co, "add", "-A")
        git(self.co, "commit", "-qm", "second")
        self.refused("exactly one commit")

    def test_refuses_non_library_changes_dirty_trees_and_bad_markers(self):
        self.author(path="scripts/tool.py")
        self.request()
        self.refused("only TauCeti/")
        git(self.co, "checkout", "-q", "-f", "main")
        self.author(branch=f"roadmap/other-{WID}")
        (self.co / "TauCeti/Untracked.lean").write_text("-- left over\n")
        self.request()
        self.refused("uncommitted or untracked")
        (self.co / "TauCeti/Untracked.lean").unlink()
        (self.co / "notes.txt").write_text("scratch outside the library still taints the evidence\n")
        self.request()
        self.refused("uncommitted or untracked")
        (self.co / "notes.txt").unlink()
        self.request(body="This PR has no marker.\n")
        self.refused("exactly one tauceti-target marker")
        self.request(body=BODY + MARKER.replace("big-cell-multiplication", "other"))
        self.refused("found 2")


class Lifecycle(Fixture):
    def test_candidates_rate_limit_expire_and_exhaust_without_deleting(self):
        parked = self.park()
        now = parked.record["created_at"]
        self.assertEqual(rp.candidates(self.state, now=now + 10), [], "just checked")
        self.assertEqual([p.key for p in rp.candidates(self.state, now=now + rp.RECHECK_S + 1)], [parked.key])
        parked.record["launches"] = rp.MAX_LAUNCHES
        parked.save()
        self.assertEqual(rp.candidates(self.state, now=now + rp.RECHECK_S + 1), [])
        kept = rp.root(self.state) / "expired" / parked.path.name
        self.assertEqual(json.loads((kept / "record.json").read_text())["retired_because"], "exhausted")
        self.assertTrue((kept / "change.patch").is_file())

    def test_expiry(self):
        parked = self.park()
        self.assertEqual(rp.candidates(self.state, now=parked.record["created_at"] + rp.MAX_AGE_S + 1), [])
        self.assertTrue((rp.root(self.state) / "expired" / parked.path.name / "body.md").is_file())

    def test_settle_published_keeps_the_record_out_of_rotation(self):
        parked = self.park()
        parked.record["resume_branch"] = f"roadmap/big-cell-r2-{WID}"
        rp.mark_launch(parked)
        rp.settle(parked, {f"roadmap/big-cell-r2-{WID}": "a" * 40})
        self.assertEqual(parked.path.parent.name, "expired")
        self.assertEqual(parked.record["retired_because"], "published")
        self.assertTrue(parked.body.is_file(), "a push without its PR can still be recovered by hand")

    def test_settle_unpublished_keeps_then_retires(self):
        parked = self.park()
        rp.mark_launch(parked)
        rp.settle(parked, None)
        self.assertEqual(parked.path.parent.name, "parked")
        rp.mark_launch(parked)
        rp.settle(parked, {})
        self.assertEqual(parked.path.parent.name, "expired")

    def test_resume_branch_never_reuses_a_local_name(self):
        parked = self.park()  # the original branch is still a local ref, as in production
        self.assertEqual(rp.resume_branch(self.co, parked), f"roadmap/big-cell-r2-{WID}")
        git(self.co, "branch", f"roadmap/big-cell-r2-{WID}")
        self.assertEqual(rp.resume_branch(self.co, parked), f"roadmap/big-cell-r3-{WID}")
        git(self.co, "branch", "-D", f"roadmap/big-cell-{WID}", f"roadmap/big-cell-r2-{WID}")
        self.assertEqual(rp.resume_branch(self.co, parked), f"roadmap/big-cell-{WID}")


class Resume(Fixture):
    """resume_parked_roadmap against a real checkout whose main has moved on."""

    def setUp(self):
        super().setUp()
        self.parked = self.park()
        (self.co / "TauCeti/Other.lean").write_text("-- main moved on\n")
        git(self.co, "add", "-A")
        git(self.co, "commit", "-qm", "main moves")
        self.main = git(self.co, "rev-parse", "HEAD")
        self.parked.record["checked_at"] = 0
        self.parked.save()
        self.gh = SimpleNamespace(open_prs=Mock(return_value=[]), merged_prs=Mock(return_value=[]))
        self.claims = SimpleNamespace(begin_target_work=Mock(return_value=0))
        self.where = self.co
        self.w = SimpleNamespace(
            cfg=SimpleNamespace(state=self.state, checkout=self.co, wid=WID), gh=self.gh, claims=self.claims
        )
        for context in (
            patch("tauceti_worker.worker_sources.current", return_value=None),
            patch.dict(os.environ, {"TAUCETI_BASE_BRANCH": "main"}),
        ):
            context.start()
            self.addCleanup(context.stop)

    def resume(self, rc=0, skip=(), area="CFSGStatement", unrestricted=False):
        with patch.object(rp, "sources_check", Mock(return_value=(rc, "out"))) as check:
            return work.resume_parked_roadmap(self.w, list(skip), area, unrestricted, self.main), check

    def on_main(self):
        self.assertEqual(git(self.co, "symbolic-ref", "--short", "HEAD"), "main")
        self.assertEqual(git(self.co, "rev-parse", "HEAD"), self.main)
        self.assertFalse((self.co / NEW_FILE).exists())

    def test_launches_with_the_commit_applied_on_current_main(self):
        parked, check = self.resume()
        self.assertIsNotNone(parked)
        check.assert_called_once_with(self.co, self.main)
        self.assertEqual(git(self.co, "symbolic-ref", "--short", "HEAD"), f"roadmap/big-cell-r2-{WID}")
        self.assertEqual(git(self.co, "rev-parse", "HEAD~1"), self.main)
        self.assertEqual(git(self.co, "rev-parse", "main"), self.main, "no existing branch moves")
        self.assertEqual(git(self.co, "rev-parse", f"roadmap/big-cell-{WID}"), self.parked.record["head"])
        self.assertTrue((self.co / NEW_FILE).is_file())
        self.claims.begin_target_work.assert_called_once_with("ChevalleyGroups", "big-cell-multiplication")
        record = json.loads((parked.path / "record.json").read_text())
        self.assertEqual((record["launches"], record["resume_branch"]), (0, f"roadmap/big-cell-r2-{WID}"))

    def test_still_blocked_restores_main_and_waits(self):
        parked, _ = self.resume(rc=1)
        self.assertIsNone(parked)
        self.on_main()
        self.assertNotIn(f"roadmap/big-cell-r2-{WID}", git(self.co, "branch", "--list"))
        record = json.loads((self.parked.path / "record.json").read_text())
        self.assertEqual(record["launches"], 0)
        self.assertGreater(record["checked_at"], 0)
        self.claims.begin_target_work.assert_not_called()

    def test_claimed_elsewhere_costs_no_attempt(self):
        self.claims.begin_target_work.return_value = 1
        parked, _ = self.resume()
        self.assertIsNone(parked)
        self.on_main()
        self.assertEqual(json.loads((self.parked.path / "record.json").read_text())["launches"], 0)

    def test_no_claims_object_means_no_launch(self):
        self.w.claims = None
        self.assertIsNone(self.resume()[0])
        self.on_main()

    def test_pinned_rounds_resume_only_their_own_area(self):
        parked, check = self.resume(area="Elsewhere")
        self.assertIsNone(parked)
        check.assert_not_called()
        self.assertEqual(json.loads((self.parked.path / "record.json").read_text())["checked_at"], 0)
        self.assertIsNotNone(self.resume(area="Elsewhere", unrestricted=True)[0])

    def test_other_repositories_records_are_left_alone(self):
        self.parked.record["repository"] = "someone/Else"
        self.parked.save()
        parked, check = self.resume()
        self.assertIsNone(parked)
        check.assert_not_called()

    def test_local_trouble_keeps_the_record_and_restores(self):
        with patch.object(rp, "apply", side_effect=rp.Unavailable("git has no committer identity")):
            parked, check = self.resume()
        self.assertIsNone(parked)
        check.assert_not_called()
        self.on_main()
        self.assertEqual(self.parked.path.parent.name, "parked")
        self.assertTrue(self.parked.path.exists())

    def test_an_unrestorable_checkout_stops_the_round(self):
        with patch.object(rp, "restore", side_effect=rp.Unavailable("could not restore")):
            with self.assertRaises(Die):
                self.resume(rc=1)

    def test_a_detached_linked_worktree_stays_detached(self):
        linked = self.root / "linked"
        git(self.co, "worktree", "add", "-q", "--detach", str(linked), "main")
        self.w.cfg.checkout = linked
        parked, _ = self.resume(rc=1)
        self.assertIsNone(parked)
        self.assertEqual(subprocess.run(["git", "-C", str(linked), "symbolic-ref", "-q", "HEAD"]).returncode, 1)
        self.assertEqual(git(linked, "rev-parse", "HEAD"), self.main)
        self.assertEqual(git(self.co, "rev-parse", "main"), self.main)
        self.parked.record["checked_at"] = 0
        self.parked.save()
        parked, _ = self.resume()
        self.assertIsNotNone(parked)
        self.assertEqual(git(linked, "symbolic-ref", "--short", "HEAD"), f"roadmap/big-cell-r2-{WID}")

    def test_an_open_duplicate_retires_the_record_without_checking(self):
        self.gh.open_prs.return_value = [{"number": 7, "body": MARKER}]
        parked, check = self.resume()
        self.assertIsNone(parked)
        check.assert_not_called()
        self.assertEqual(
            json.loads((rp.root(self.state) / "expired" / self.parked.path.name / "record.json").read_text())[
                "retired_because"
            ],
            "superseded",
        )

    def test_unreadable_pull_requests_defer(self):
        self.gh.open_prs.return_value = None
        parked, check = self.resume()
        self.assertIsNone(parked)
        check.assert_not_called()
        self.assertTrue(self.parked.path.exists())

    def test_skipped_area_and_conflicts(self):
        self.assertIsNone(self.resume(skip=["ChevalleyGroups"])[0])
        self.assertTrue(self.parked.path.exists())
        (self.co / NEW_FILE).parent.mkdir(parents=True, exist_ok=True)
        (self.co / NEW_FILE).write_text("-- someone else's file at the same path\n")
        git(self.co, "add", "-A")
        git(self.co, "commit", "-qm", "conflicting")
        self.main = git(self.co, "rev-parse", "HEAD")
        parked, check = self.resume()
        self.assertIsNone(parked)
        check.assert_not_called()
        self.assertEqual(git(self.co, "rev-parse", "HEAD"), self.main)
        self.assertTrue((rp.root(self.state) / "expired" / self.parked.path.name).is_dir())


class Round(Fixture):
    """do_roadmap wiring, with the launch and every network read mocked (as roadmap_claim_namespace)."""

    def setUp(self):
        super().setUp()
        self.cfg = SimpleNamespace(state=self.state, wid=WID, checkout=self.co, logdir=self.root / "logs")
        self.worker = SimpleNamespace(cfg=self.cfg, gh=None, claims=None)
        self.opts = SimpleNamespace(agent_name="Codex", work_model="codex", source=None)
        self.launch = Mock(return_value=0)
        self.publications = Mock(return_value={})
        for context in (
            patch.dict(
                os.environ,
                {
                    "TAUCETI_ROADMAP_TARGETS": "",
                    "TAUCETI_RESPECT_CLAIMS": "false",
                    "TAUCETI_ROADMAP_SKIP": "",
                    "TAUCETI_WORKER_ID": WID,
                },
            ),
            patch.object(work, "ensure_fork", return_value="alice/TauCeti"),
            patch.object(work, "avoid_list", return_value="none"),
            patch.object(
                work, "fetch_ref", side_effect=lambda repo, dest: Path(dest).mkdir(parents=True, exist_ok=True) or True
            ),
            patch.object(work, "prepare_checkout", return_value=True),
            patch.object(work, "run_agent_host", self.launch),
            patch("tauceti_worker.worker_sources.current", return_value=None),
            patch.object(github, "_resolve_claims_repo", return_value="alice/claims"),
            patch("tauceti_worker.activity.current_round_id", return_value="scope"),
            patch("tauceti_worker.self_tested_label.scoped_publications", self.publications),
        ):
            context.start()
            self.addCleanup(context.stop)

    def round(self):
        return work.do_roadmap(self.worker, None, Candidate(0, "", "CFSGStatement"), self.opts, bubble=False)

    def test_ordinary_round_offers_parking_and_captures_the_request(self):
        def agent(checkout, prompt, *a, **kw):
            self.assertIn("## If a worker-side source guard blocks a finished commit", prompt)
            self.assertIn(f"{rp.handoff_dir(self.state)}/body.md", prompt)
            self.assertIn(f"roadmap/<short-slug>-{WID}", prompt)
            self.author()
            (rp.handoff_dir(self.state) / "body.md").write_text(BODY)
            return 0

        self.launch.side_effect = agent
        with patch.object(rp, "sources_check", Mock(return_value=(1, f"{GUARD_FILE}:15: forbidden\n"))):
            self.assertEqual(self.round(), 0)
        parked = list((rp.root(self.state) / "parked").iterdir())
        self.assertEqual(len(parked), 1)
        self.assertEqual(json.loads((parked[0] / "record.json").read_text())["area"], "CFSGStatement")

    def test_published_round_never_parks(self):
        def agent(checkout, prompt, *a, **kw):
            self.author()
            (rp.handoff_dir(self.state) / "body.md").write_text(BODY)
            return 0

        self.launch.side_effect = agent
        self.publications.return_value = {f"roadmap/big-cell-{WID}": "a" * 40}
        check = Mock(return_value=(1, f"{GUARD_FILE}:15: forbidden\n"))
        with patch.object(rp, "sources_check", check):
            self.round()
        check.assert_not_called()
        self.assertFalse((rp.root(self.state) / "parked").exists())

    def test_operator_guidance_rounds_neither_offer_nor_resume(self):
        os.environ["TAUCETI_EXTRA_ROADMAP_PROMPT"] = "Prefer the Weyl group milestones."
        self.addCleanup(os.environ.pop, "TAUCETI_EXTRA_ROADMAP_PROMPT", None)
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        with patch.object(work, "resume_parked_roadmap") as resume:
            self.round()
        resume.assert_not_called()
        self.assertNotIn("## If a worker-side source guard blocks", prompts[0])

    def test_cross_source_rounds_neither_offer_nor_capture(self):
        self.worker.cross_source_targets = [{"number": 1, "body": ""}]

        def agent(checkout, prompt, *a, **kw):
            self.assertNotIn("## If a worker-side source guard blocks", prompt)
            self.author()
            (rp.handoff_dir(self.state) / "body.md").write_text(BODY)
            return 0

        self.launch.side_effect = agent
        check = Mock(return_value=(1, f"{GUARD_FILE}:15: forbidden\n"))
        with patch.object(rp, "sources_check", check):
            self.round()
        check.assert_not_called()

    def test_bookkeeping_failure_never_replaces_the_round_outcome(self):
        def agent(checkout, prompt, *a, **kw):
            self.author()
            (rp.handoff_dir(self.state) / "body.md").write_text(BODY)
            return 0

        self.launch.side_effect = agent
        with patch.object(rp, "capture", side_effect=OSError("disk full")):
            self.assertEqual(self.round(), 0)

    def test_eligible_record_runs_the_resume_prompt_and_settles(self):
        self.author()
        self.request()
        parked, why = self.capture()
        self.assertIsNotNone(parked, why)
        git(self.co, "checkout", "-q", "-f", "main")
        parked.record["checked_at"] = 0
        parked.save()
        self.worker.gh = SimpleNamespace(open_prs=Mock(return_value=[]), merged_prs=Mock(return_value=[]))
        self.worker.claims = SimpleNamespace(begin_target_work=Mock(return_value=0))
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        self.publications.return_value = {f"roadmap/big-cell-r2-{WID}": "b" * 40}
        holds = patch.object(work, "avoid_list", side_effect=lambda gh, area, respect: f"HOLD: {area}")
        holds.start()
        self.addCleanup(holds.stop)
        with patch.object(rp, "sources_check", Mock(return_value=(0, "local-sources: PASS\n"))):
            self.assertEqual(self.round(), 0)
        self.assertEqual(len(prompts), 1)
        self.assertIn("You are resuming a pull request", prompts[0])
        self.assertIn(str(parked.body), prompts[0])
        self.assertIn(f'git-safe-push" "roadmap/big-cell-r2-{WID}"', prompts[0])
        self.assertNotIn("## If a worker-side source guard blocks", prompts[0])
        self.assertIn("HOLD: ChevalleyGroups", prompts[0], "the resumed target's own area holds are read")
        kept = rp.root(self.state) / "expired" / parked.path.name / "record.json"
        record = json.loads(kept.read_text())
        self.assertEqual((record["launches"], record["retired_because"]), (1, "published"))

    def parked_for_resume(self, area):
        self.author()
        self.request()
        parked, why = self.capture()
        self.assertIsNotNone(parked, why)
        git(self.co, "checkout", "-q", "-f", "main")
        parked.record["area"] = area
        parked.record["checked_at"] = 0
        parked.save()
        self.worker.gh = SimpleNamespace(open_prs=Mock(return_value=[]), merged_prs=Mock(return_value=[]))
        self.worker.claims = SimpleNamespace(begin_target_work=Mock(return_value=0))
        return parked

    def round_with_skip(self, reason, skip):
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        guard = Mock(return_value=(0, "local-sources: PASS\n"))
        with (
            patch.dict(os.environ, {"TAUCETI_ROADMAP_SKIP": skip}),
            patch.object(rp, "sources_check", guard),
        ):
            self.assertEqual(work.do_roadmap(self.worker, None, Candidate(0, "", reason), self.opts, bubble=False), 0)
        self.assertEqual(len(prompts), 1)
        return prompts[0], guard

    def test_pinned_area_in_skip_still_resumes_its_parked_commit(self):
        # --roadmap-only ChevalleyGroups overrides --roadmap-skip ChevalleyGroups for authoring, so
        # the parked ChevalleyGroups commit must be reconsidered too.
        self.parked_for_resume("ChevalleyGroups")
        prompt, guard = self.round_with_skip("ChevalleyGroups", "ChevalleyGroups,Topology")
        guard.assert_called_once()
        self.assertIn("You are resuming a pull request", prompt)

    def test_unrestricted_round_leaves_a_parked_commit_in_a_skipped_area(self):
        parked = self.parked_for_resume("ChevalleyGroups")
        prompt, guard = self.round_with_skip("any", "ChevalleyGroups,Topology")
        guard.assert_not_called()
        self.assertNotIn("You are resuming a pull request", prompt)
        self.assertTrue(parked.path.exists())
        self.assertEqual(json.loads((parked.path / "record.json").read_text())["checked_at"], 0)

    def test_pinned_area_does_not_lift_the_skip_of_another_target_area(self):
        # A record parked by a round pinned to CFSGStatement can target ChevalleyGroups; pinning
        # CFSGStatement (itself skipped) overrides only the skip of CFSGStatement.
        self.parked_for_resume("CFSGStatement")
        prompt, guard = self.round_with_skip("CFSGStatement", "CFSGStatement,ChevalleyGroups")
        guard.assert_not_called()
        self.assertNotIn("You are resuming a pull request", prompt)


def installed_toolchain():
    """A Lean toolchain elan already has, for the real `sources` phase; None skips that test."""
    try:
        listed = subprocess.run(["elan", "toolchain", "list"], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    names = [line.split()[0] for line in listed.splitlines() if line.strip() and not line.startswith("no ")]
    return names[0] if names else None


@unittest.skipUnless(installed_toolchain(), "needs elan with an installed Lean toolchain")
class InstalledGuard(Fixture):
    """The real TauCetiTools `sources` phase: its CLI and diagnostic format are what capture parses."""

    def setUp(self):
        super().setUp()
        (self.co / "lean-toolchain").write_text(installed_toolchain() + "\n")
        (self.co / "TauCeti.lean").write_text("module\n")
        (self.co / GUARD_FILE).write_text(
            "module\n\nset_option maxHeartbeats 400000 in\npublic theorem a : True := trivial\n"
        )
        git(self.co, "add", "-A")
        git(self.co, "commit", "-qm", "main with a guard finding")
        self.base = git(self.co, "rev-parse", "HEAD")
        git(self.co, "update-ref", "refs/remotes/origin/main", self.base)

    def test_a_finding_in_an_unchanged_file_is_parked(self):
        self.author(text="module\n\npublic theorem b : True := trivial\n")
        self.request()
        parked, why = rp.capture(self.state, self.co, self.base, wid=WID, area="CFSGStatement", repository=TAUCETI)
        self.assertIsNotNone(parked, why)
        self.assertEqual(parked.record["blocked_by"]["cited"], [GUARD_FILE])

    def test_a_finding_in_the_change_is_not(self):
        self.author(text="module\n\nset_option maxHeartbeats 1 in\npublic theorem b : True := trivial\n")
        self.request()
        parked, why = rp.capture(self.state, self.co, self.base, wid=WID, area="CFSGStatement", repository=TAUCETI)
        self.assertIsNone(parked)
        self.assertIn(NEW_FILE, why)


if __name__ == "__main__":
    unittest.main()
