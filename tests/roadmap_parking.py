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
     host rounds, and captures a request after a round that published nothing. A goal whose lists
     are unavailable falls back to one of the goal's areas and does not resume parked work from
     another area. An automatic round resumes only records whose designated area and focus are
     current core areas, unless --all-roadmaps. Empty or any rounds do not park.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import importlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tauceti_worker import roadmap_parking as rp  # noqa: E402
from tauceti_worker.config import AdmissionUnavailable, Die  # noqa: E402
from tauceti_worker.constants import TAUCETI  # noqa: E402
from tauceti_worker.github import GitHubError  # noqa: E402
from tauceti_worker.survey import Candidate  # noqa: E402
from tauceti_worker.targets import MergedPRs  # noqa: E402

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
        self.assertEqual(parked.blob(0).read_text(), "theorem x : True := trivial\n")
        self.assertIn("feat: big cell", parked.message.read_text())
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
        self.request(body=BODY + MARKER)
        self.refused("found 2")
        self.request(body=BODY + MARKER.replace("}-->", ',"partial":true}-->'))
        self.refused("found 2")

    def test_any_round_does_not_park(self):
        self.author()
        self.request(body=BODY + "Consumer roadmap: MeasureTheory\n")
        parked, why = rp.capture(
            self.state, self.co, self.base, wid=WID, area="any", repository=TAUCETI, runner=guard(GUARD_FILE)
        )
        self.assertIsNone(parked)
        self.assertIn("concrete roadmap this round pinned or drew", why)
        self.assertFalse((rp.root(self.state) / "parked").exists() and any((rp.root(self.state) / "parked").iterdir()))

    def test_body_examples_cannot_change_the_host_area(self):
        self.author()
        self.request(body=BODY + "<!-- Consumer roadmap: MeasureTheory -->\nRoadmap: MeasureTheory\n")
        parked, why = self.capture()
        self.assertIsNotNone(parked, why)
        self.assertEqual(parked.record["area"], "CFSGStatement")

    def test_dotted_and_wildcard_target_ids_are_kept(self):
        self.author()
        self.request(body=BODY.replace("big-cell-multiplication", "foo.bar"))
        parked, why = self.capture()
        self.assertIsNotNone(parked, why)
        self.assertEqual(parked.record["id"], "foo.bar")
        self.assertEqual(
            [p.key for p in rp.candidates(self.state, now=parked.record["created_at"] + rp.RECHECK_S + 1)], [parked.key]
        )

    def test_crlf_source_bytes_survive_the_stored_patch(self):
        payload = "module\r\n\r\n"
        self.author(text=payload)
        self.request()
        parked, why = self.capture()
        self.assertIsNotNone(parked, why)
        self.assertIn(b"\r\n", parked.blob(0).read_bytes())
        git(self.co, "checkout", "-q", "-f", "main")
        self.assertEqual(rp.apply(self.co, parked), "applied")
        self.assertEqual((self.co / NEW_FILE).read_bytes(), payload.encode())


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
        self.assertTrue((kept / "message.txt").is_file())

    def test_expiry(self):
        parked = self.park()
        self.assertEqual(rp.candidates(self.state, now=parked.record["created_at"] + rp.MAX_AGE_S + 1), [])
        self.assertTrue((rp.root(self.state) / "expired" / parked.path.name / "body.md").is_file())

    def test_damaged_records_are_quarantined_without_blocking_the_queue(self):
        parked = self.park()
        parked.record["checked_at"] = None
        parked.save()
        logs = []
        self.assertEqual(
            rp.candidates(self.state, now=parked.record["created_at"] + rp.RECHECK_S + 1, log=logs.append), []
        )
        kept = rp.root(self.state) / "quarantine" / parked.path.name
        self.assertTrue((kept / "record.json").is_file())
        self.assertTrue((kept / "message.txt").is_file())
        self.assertTrue(any("damaged record" in line for line in logs))

    def test_a_record_missing_its_body_is_quarantined(self):
        parked = self.park()
        parked.body.unlink()
        self.assertEqual(rp.candidates(self.state, now=parked.record["created_at"] + rp.RECHECK_S + 1), [])
        self.assertTrue((rp.root(self.state) / "quarantine" / parked.path.name / "message.txt").is_file())

    def test_stray_directories_are_ignored_not_quarantined(self):
        parked = self.park()
        stray = rp.root(self.state) / "parked" / "notes"
        stray.mkdir()
        (stray / "readme.txt").write_text("not a record\n")
        due = rp.candidates(self.state, now=parked.record["created_at"] + rp.RECHECK_S + 1)
        self.assertEqual([p.key for p in due], [parked.key])
        self.assertTrue(stray.is_dir())
        self.assertFalse((rp.root(self.state) / "quarantine").exists())

    def test_damaged_prompt_fields_and_bodies_are_quarantined(self):
        def fresh():
            git(self.co, "checkout", "-q", "-f", "main")
            subprocess.run(
                ["git", "-C", str(self.co), "branch", "-D", f"roadmap/big-cell-{WID}"],
                capture_output=True,
                env={**os.environ, **GIT_ENV},
            )
            return self.park()

        parked = fresh()
        parked.record.pop("blocked_by")
        parked.save()
        self.assertEqual(rp.candidates(self.state, now=parked.record["created_at"] + rp.RECHECK_S + 1), [])
        self.assertTrue((rp.root(self.state) / "quarantine" / parked.path.name).is_dir())

        parked = fresh()
        parked.body.write_text("")
        self.assertEqual(rp.candidates(self.state, now=parked.record["created_at"] + rp.RECHECK_S + 1), [])

        parked = fresh()
        parked.body.write_text(
            BODY.replace("ChevalleyGroups", "MeasureTheory").replace("big-cell-multiplication", "other")
        )
        self.assertEqual(rp.candidates(self.state, now=parked.record["created_at"] + rp.RECHECK_S + 1), [])

        parked = fresh()
        parked.record["checked_at"] = 10**400
        parked.save()
        self.assertEqual(rp.candidates(self.state, now=time.time()), [])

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
            patch.object(work, "avoid_list", return_value="none"),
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

    def test_already_integrated_patch_is_retired_without_a_resume(self):
        (self.co / NEW_FILE).parent.mkdir(parents=True, exist_ok=True)
        (self.co / NEW_FILE).write_text("theorem x : True := trivial\n")
        git(self.co, "add", "-A")
        git(self.co, "commit", "-qm", "main already has the parked change")
        self.main = git(self.co, "rev-parse", "HEAD")
        parked, check = self.resume()
        self.assertIsNone(parked)
        check.assert_not_called()
        self.assertEqual(git(self.co, "symbolic-ref", "--short", "HEAD"), "main")
        self.assertEqual(git(self.co, "rev-parse", "HEAD"), self.main)
        kept = json.loads((rp.root(self.state) / "expired" / self.parked.path.name / "record.json").read_text())
        self.assertEqual(kept["retired_because"], "integrated")

    def test_incomplete_merged_listing_defers_when_absence_is_unproven(self):
        self.gh.merged_prs.return_value = MergedPRs(
            [{"number": n, "body": "", "state": "MERGED", "baseRefName": "main"} for n in range(1, 31)],
            complete=False,
        )
        parked, check = self.resume()
        self.assertIsNone(parked)
        check.assert_not_called()
        self.assertTrue(self.parked.path.exists())
        self.assertGreater(json.loads((self.parked.path / "record.json").read_text())["checked_at"], 0)
        self.assertEqual(self.gh.merged_prs.call_count, 1)

    def test_one_merged_listing_is_used_for_the_marker_and_coverage(self):
        incomplete = MergedPRs(
            [{"number": n, "body": "", "state": "MERGED", "baseRefName": "main"} for n in range(1, 31)],
            complete=False,
        )
        complete = MergedPRs(
            [{"number": 31, "body": MARKER, "state": "MERGED", "baseRefName": "main"}],
            complete=True,
        )
        self.gh.merged_prs.side_effect = [incomplete, complete]
        parked, check = self.resume()
        self.assertIsNone(parked)
        check.assert_not_called()
        self.assertEqual(self.gh.merged_prs.call_count, 1)
        self.assertTrue(self.parked.path.exists())

    def test_unexpected_replay_topology_is_quarantined(self):
        self.parked.blob(0).write_bytes(b"theorem y : True := trivial\n")
        parked, check = self.resume()
        self.assertIsNone(parked)
        check.assert_not_called()
        self.on_main()
        self.assertTrue((rp.root(self.state) / "quarantine" / self.parked.path.name).is_dir())

    def test_claim_namespace_lookup_failure_keeps_the_record(self):
        self.claims.begin_target_work.side_effect = GitHubError("offline")
        parked, check = self.resume()
        self.assertIsNone(parked)
        check.assert_called_once()
        self.on_main()
        self.assertTrue(self.parked.path.exists())
        self.assertEqual(json.loads((self.parked.path / "record.json").read_text())["launches"], 0)

    def test_skipped_designated_area_is_not_resumed_through_another_target(self):
        self.parked.record["area"] = "CFSGStatement"
        self.parked.record["focus"] = "ChevalleyGroups"
        self.parked.save()
        parked, check = self.resume(skip=["CFSGStatement"], unrestricted=True)
        self.assertIsNone(parked)
        check.assert_not_called()
        self.assertTrue(self.parked.path.exists())

    def test_duplicate_scan_stops_after_the_first_superseded_record(self):
        first = self.parked
        git(self.co, "checkout", "-q", "-f", "main")
        self.author(branch=f"roadmap/second-{WID}")
        self.request(body=BODY.replace("big-cell-multiplication", "second-target"))
        second, why = rp.capture(
            self.state, self.co, self.main, wid=WID, area="CFSGStatement", repository=TAUCETI, runner=guard(GUARD_FILE)
        )
        self.assertIsNotNone(second, why)
        git(self.co, "checkout", "-q", "-f", "main")
        first.record["checked_at"] = 0
        first.save()
        second.record["checked_at"] = 0
        second.save()
        ordered = sorted((rp.root(self.state) / "parked").iterdir())
        leading = json.loads((ordered[0] / "record.json").read_text())
        trailing = ordered[1]
        marker = (
            MARKER
            if leading["id"] == "big-cell-multiplication"
            else MARKER.replace("big-cell-multiplication", "second-target")
        )
        self.gh.open_prs.return_value = [{"number": 7, "body": marker}]
        parked, check = self.resume()
        self.assertIsNone(parked)
        check.assert_not_called()
        self.assertEqual(self.gh.open_prs.call_count, 1)
        self.assertTrue(trailing.exists())
        self.assertEqual(json.loads((trailing / "record.json").read_text())["checked_at"], 0)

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

    def handoff_body(self, prompt):
        match = re.search(r"`([^`]+/body\.md)`", prompt)
        self.assertIsNotNone(match, prompt)
        return Path(match.group(1))

    def test_ordinary_round_offers_parking_and_captures_the_request(self):
        def agent(checkout, prompt, *a, **kw):
            self.assertIn("## If a worker-side source guard blocks a finished commit", prompt)
            body = self.handoff_body(prompt)
            self.assertTrue(str(body).startswith(str(rp.handoff_dir(self.state))))
            self.assertNotEqual(body.parent, rp.handoff_dir(self.state))
            self.assertIn(f"roadmap/<short-slug>-{WID}", prompt)
            self.author()
            body.write_text(BODY)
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
            self.handoff_body(prompt).write_text(BODY)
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
            return 0

        self.launch.side_effect = agent
        check = Mock(return_value=(1, f"{GUARD_FILE}:15: forbidden\n"))
        with patch.object(rp, "sources_check", check):
            self.round()
        check.assert_not_called()

    def test_bookkeeping_failure_never_replaces_the_round_outcome(self):
        def agent(checkout, prompt, *a, **kw):
            self.author()
            self.handoff_body(prompt).write_text(BODY)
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

    GOAL_ONLY_A = (
        "# Goal: only MeasureTheory\n<!-- tauceti-targets:v1 -->\n\n## MeasureTheory\n"
        "- [ ] `item-1` — a goal item (needs: none)\n"
    )

    def goal_checkout(self, lists_source):
        """A goal containing only MeasureTheory, with the lists branch in `lists_source`."""
        from tauceti_worker import shared_repositories as shared

        goals = self.state / "refs" / "roadmap" / "goals"
        goals.mkdir(parents=True, exist_ok=True)
        (goals / "OnlyA-items.md").write_text(self.GOAL_ONLY_A)

        def fetch(repo, dest):
            Path(dest).mkdir(parents=True, exist_ok=True)
            if lists_source is not None:
                shared._SOURCES[str(Path(dest).resolve())] = ("lists", lists_source)
            return True

        for context in (
            patch.dict(
                os.environ,
                {
                    "TAUCETI_GOAL": "OnlyA",
                    "TAUCETI_GOAL_ONLY": "0",
                    "TAUCETI_ROADMAP_LISTS_REF": "lists",
                },
            ),
            patch.object(work, "fetch_ref", side_effect=fetch),
            patch.object(work, "roadmap_areas", return_value=["MeasureTheory", "CFSGStatement", "ChevalleyGroups"]),
        ):
            context.start()
            self.addCleanup(context.stop)

    def auto_goal_round(self):
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        guard = Mock(return_value=(0, "local-sources: PASS\n"))
        with patch.object(rp, "sources_check", guard):
            self.assertEqual(work.do_roadmap(self.worker, None, Candidate(0, "", "auto"), self.opts, bubble=False), 0)
        self.assertEqual(len(prompts), 1)
        return prompts[0], guard

    def test_goal_fallback_does_not_resume_a_parked_commit_outside_the_goal(self):
        # --goal without --goal-only, lists unavailable: the round falls back to MeasureTheory.
        # The original auto selection must not make resume unrestricted and pick a parked B commit.
        parked = self.parked_for_resume("CFSGStatement")
        self.goal_checkout("unavailable")
        prompt, guard = self.auto_goal_round()
        guard.assert_not_called()
        self.assertNotIn("You are resuming a pull request", prompt)
        self.assertIn("Start with `MeasureTheory`", prompt)
        self.assertTrue(parked.path.exists())
        self.assertEqual(json.loads((parked.path / "record.json").read_text())["checked_at"], 0)

    def test_goal_fallback_resumes_a_parked_commit_from_the_fallback_area(self):
        self.parked_for_resume("MeasureTheory")
        self.goal_checkout("unavailable")
        prompt, guard = self.auto_goal_round()
        guard.assert_called_once()
        self.assertIn("You are resuming a pull request", prompt)

    def test_goal_assignment_does_not_resume_a_parked_commit_outside_the_goal(self):
        parked = self.parked_for_resume("CFSGStatement")
        self.worker.gh = SimpleNamespace(
            open_prs=Mock(return_value=[]),
            merged_prs=Mock(return_value=[]),
        )
        self.worker.claims = SimpleNamespace(begin_target_work=Mock(return_value=0))
        self.goal_checkout("branch")
        with patch.object(work, "resume_parked_roadmap") as resume:
            prompt, guard = self.auto_goal_round()
        resume.assert_not_called()
        guard.assert_not_called()
        self.assertNotIn("You are resuming a pull request", prompt)
        self.assertTrue(parked.path.exists())

    def test_goal_eligible_fallback_does_not_resume_a_parked_commit_outside_the_goal(self):
        parked = self.parked_for_resume("CFSGStatement")
        marker = '<!--tauceti-target:v1 {"focus":"MeasureTheory","id":"item-1"}-->'
        self.worker.gh = SimpleNamespace(
            open_prs=Mock(return_value=[{"number": 7, "body": marker}]),
            merged_prs=Mock(return_value=[]),
        )
        self.goal_checkout("branch")
        with patch.object(work, "resume_parked_roadmap") as resume:
            prompt, guard = self.auto_goal_round()
        resume.assert_not_called()
        guard.assert_not_called()
        self.assertNotIn("You are resuming a pull request", prompt)
        self.assertIn("Start with `MeasureTheory`", prompt)
        self.assertTrue(parked.path.exists())

    def core_checkout(self, *, extra_core=()):
        """Only MeasureTheory is core, plus any `extra_core` areas. CFSGStatement stays non-core."""
        root = self.state / "refs" / "roadmap" / "TauCetiRoadmap"
        core_areas = {"MeasureTheory", *extra_core}
        for area in ("MeasureTheory", "CFSGStatement", "ChevalleyGroups"):
            (root / area).mkdir(parents=True, exist_ok=True)
            (root / area / "metadata.toml").write_text("core = true\n" if area in core_areas else 'topic = "math.GR"\n')
            (root / area / "README.md").write_text(f"# {area}\n")
        core = frozenset(core_areas)
        for context in (
            patch.object(work, "roadmap_areas", return_value=["MeasureTheory", "CFSGStatement", "ChevalleyGroups"]),
            patch.object(work, "roadmap_core_areas", return_value=core),
            patch.object(work, "random_roadmap_area", return_value="MeasureTheory"),
        ):
            context.start()
            self.addCleanup(context.stop)

    def test_automatic_round_does_not_resume_a_parked_non_core_area(self):
        # Parked under --roadmap-only CFSGStatement, then the worker restarts with defaults and
        # only MeasureTheory marked core. The automatic round draws MeasureTheory and must not
        # resume the non-core CFSGStatement commit.
        parked = self.parked_for_resume("CFSGStatement")
        self.core_checkout()
        prompt, guard = self.auto_goal_round()
        guard.assert_not_called()
        self.assertNotIn("You are resuming a pull request", prompt)
        self.assertTrue(parked.path.exists())
        self.assertEqual(json.loads((parked.path / "record.json").read_text())["checked_at"], 0)

    def test_all_roadmaps_lets_an_automatic_round_resume_a_non_core_area(self):
        self.parked_for_resume("CFSGStatement")
        self.core_checkout()
        with patch.dict(os.environ, {"TAUCETI_ALL_ROADMAPS": "1"}):
            prompt, guard = self.auto_goal_round()
        guard.assert_called_once()
        self.assertIn("You are resuming a pull request", prompt)

    def test_automatic_round_does_not_resume_a_linked_non_core_prerequisite(self):
        parked = self.parked_for_resume("CFSGStatement")
        self.core_checkout()
        readme = self.state / "refs" / "roadmap" / "TauCetiRoadmap" / "MeasureTheory" / "README.md"
        readme.write_text(
            "# MeasureTheory\n\nThis roadmap takes [CFSGStatement](../CFSGStatement/README.md) as a prerequisite.\n"
        )
        prompt, guard = self.auto_goal_round()
        guard.assert_not_called()
        self.assertNotIn("You are resuming a pull request", prompt)
        self.assertTrue(parked.path.exists())

    def test_automatic_round_resumes_only_when_area_and_focus_are_core(self):
        self.parked_for_resume("MeasureTheory")
        self.core_checkout(extra_core=("ChevalleyGroups",))
        prompt, guard = self.auto_goal_round()
        guard.assert_called_once()
        self.assertIn("You are resuming a pull request", prompt)

    def test_automatic_round_does_not_resume_a_core_area_with_a_non_core_focus(self):
        parked = self.parked_for_resume("MeasureTheory")
        self.core_checkout()
        prompt, guard = self.auto_goal_round()
        guard.assert_not_called()
        self.assertNotIn("You are resuming a pull request", prompt)
        self.assertTrue(parked.path.exists())

    def test_global_round_does_not_resume_a_fleet_focus_area_outside_core(self):
        # Explicitly empty TAUCETI_ROADMAP_ONLY leaves the round unfocused even when a Fleet
        # policy names non-core CFSGStatement. Resume must use that selected scope, not add B.
        parked = self.parked_for_resume("CFSGStatement")
        self.core_checkout()
        policy = self.root / "fleet-policy.json"
        policy.write_text(
            json.dumps(
                {
                    "version": 1,
                    "expires_at": time.time() + 20,
                    "workers": [WID],
                    "roadmap_focus": {"workers": [WID], "areas": ["CFSGStatement"]},
                }
            )
        )
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        guard = Mock(return_value=(0, "local-sources: PASS\n"))
        with (
            patch.dict(
                os.environ,
                {"TAUCETI_ROADMAP_ONLY": "", "TAUCETI_FLEET_ADMISSION_FILE": str(policy)},
            ),
            patch.object(rp, "sources_check", guard),
        ):
            scope, global_pick, focused = work.round_scope(
                self.worker, SimpleNamespace(only=[], prs=(), source=None), True
            )
            self.assertEqual((scope, global_pick, focused), ("", True, False))
            self.assertEqual(
                work.automatic_resume_areas(scope or "any", self.state / "refs" / "roadmap" / "TauCetiRoadmap"),
                frozenset({"MeasureTheory"}),
            )
            self.assertEqual(
                work.do_roadmap(self.worker, None, Candidate(0, "", scope), self.opts, bubble=False),
                0,
            )
        guard.assert_not_called()
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("You are resuming a pull request", prompts[0])
        self.assertTrue(parked.path.exists())
        self.assertEqual(json.loads((parked.path / "record.json").read_text())["checked_at"], 0)

    def test_focused_round_resumes_only_its_concrete_area(self):
        self.parked_for_resume("CFSGStatement")
        self.core_checkout()
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        guard = Mock(return_value=(0, "local-sources: PASS\n"))
        with patch.object(rp, "sources_check", guard):
            self.assertEqual(
                work.do_roadmap(self.worker, None, Candidate(0, "", "CFSGStatement"), self.opts, bubble=False),
                0,
            )
        guard.assert_called_once()
        self.assertIn("You are resuming a pull request", prompts[0])

    def test_default_round_keeps_global_resume_after_the_authoring_draw(self):
        # run_round draws MeasureTheory for authoring, but the selected scope is still global.
        # A non-core parked area must not resume just because the draw picked MeasureTheory.
        parked = self.parked_for_resume("CFSGStatement")
        self.core_checkout()
        from tauceti_worker.survey import Survey

        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        guard = Mock(return_value=(0, "local-sources: PASS\n"))
        survey = Survey(worker_id=WID, roadmap_only="auto")
        opts = work.RoundOpts(only=["roadmap"], agent="codex", work_model="codex", sandbox_host=True, dry_run=False)
        self.worker.rs = None
        self.worker.counters = SimpleNamespace(read=lambda *_a, **_k: 0, write=lambda *_a, **_k: None)
        self.worker.gh = SimpleNamespace(
            repo="TauCetiProject/TauCeti",
            open_prs=Mock(return_value=[]),
            merged_prs=Mock(return_value=[]),
        )
        with (
            patch.object(work, "mirror_creds"),
            patch.object(work, "survey", return_value=survey),
            patch.object(work, "round_scope", return_value=(None, True, False)),
            patch.object(work, "roadmap_only", return_value=None),
            patch("tauceti_worker.account_pressure.count_account", return_value={"github": 0}),
            patch("tauceti_worker.account_pressure.report"),
            patch.object(
                work,
                "dispatch",
                side_effect=lambda stage, w, sv, c, opts: work.do_roadmap(w, sv, c, opts, bubble=False),
            ),
            patch.object(rp, "sources_check", guard),
        ):
            self.assertEqual(work.run_round(self.worker, opts), 0)
        self.assertIsNone(survey._selected_roadmap_scope)
        self.assertEqual(survey.roadmap_only, "MeasureTheory")
        guard.assert_not_called()
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("You are resuming a pull request", prompts[0])
        self.assertTrue(parked.path.exists())

    def test_empty_round_does_not_park(self):
        prompts = []

        def agent(checkout, prompt, *a, **kw):
            prompts.append(prompt)
            self.author()
            if "## If a worker-side source guard blocks a finished commit" in prompt:
                self.handoff_body(prompt).write_text(BODY)
            return 0

        self.launch.side_effect = agent
        with patch.object(rp, "sources_check", Mock(return_value=(1, f"{GUARD_FILE}:15: forbidden\n"))):
            self.assertEqual(
                work.do_roadmap(self.worker, None, Candidate(0, "", "any"), self.opts, bubble=False),
                0,
            )
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("## If a worker-side source guard blocks a finished commit", prompts[0])
        parked = rp.root(self.state) / "parked"
        self.assertFalse(parked.exists() and any(parked.iterdir()))

    def test_skipped_consumer_is_not_resumed_through_its_prerequisite(self):
        parked = self.parked_for_resume("CFSGStatement")
        prompt, guard = self.round_with_skip("any", "CFSGStatement")
        guard.assert_not_called()
        self.assertNotIn("You are resuming a pull request", prompt)
        self.assertTrue(parked.path.exists())

    def test_resume_prompt_reads_holds_for_the_designated_area_and_focus(self):
        parked = self.parked_for_resume("CFSGStatement")
        seen = []

        def holds(gh, area, respect):
            seen.append(area)
            return f"HOLD: {area}"

        holds_patch = patch.object(work, "avoid_list", side_effect=holds)
        holds_patch.start()
        self.addCleanup(holds_patch.stop)
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        with patch.object(rp, "sources_check", Mock(return_value=(0, "local-sources: PASS\n"))):
            self.assertEqual(
                work.do_roadmap(self.worker, None, Candidate(0, "", "CFSGStatement"), self.opts, bubble=False),
                0,
            )
        self.assertIn("CFSGStatement", seen)
        self.assertIn("ChevalleyGroups", seen)
        self.assertIn("HOLD: CFSGStatement", prompts[0])
        self.assertIn("HOLD: ChevalleyGroups", prompts[0])
        self.assertTrue((rp.root(self.state) / "expired" / parked.path.name).exists() or parked.path.exists())

    def test_fleet_refusal_before_launch_does_not_count_as_an_attempt(self):
        parked = self.parked_for_resume("CFSGStatement")
        self.launch.side_effect = AdmissionUnavailable("CI priority")
        with patch.object(rp, "sources_check", Mock(return_value=(0, "local-sources: PASS\n"))):
            for _ in range(2):
                parked.record["checked_at"] = 0
                parked.save()
                git(self.co, "checkout", "-q", "-f", "main")
                with self.assertRaises(AdmissionUnavailable):
                    self.round()
        record = json.loads((parked.path / "record.json").read_text())
        self.assertEqual(record["launches"], 0)
        self.assertTrue(parked.path.exists())
        self.assertEqual(parked.path.parent.name, "parked")

    def test_claim_lookup_outage_falls_through_to_fresh_authoring(self):
        parked = self.parked_for_resume("CFSGStatement")
        self.worker.claims.begin_target_work.side_effect = GitHubError("offline")
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        with patch.object(rp, "sources_check", Mock(return_value=(0, "local-sources: PASS\n"))):
            self.assertEqual(self.round(), 0)
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("You are resuming a pull request", prompts[0])
        self.assertIn("## If a worker-side source guard blocks a finished commit", prompts[0])
        self.assertTrue(parked.path.exists())

    def test_stale_handoff_cannot_pair_an_old_body_with_a_new_commit(self):
        stale = rp.handoff_dir(self.state)
        stale.mkdir(parents=True)
        (stale / "body.md").write_text(BODY)
        stale.chmod(0o555)
        self.addCleanup(lambda: stale.chmod(0o755) if stale.exists() else None)

        def agent(checkout, prompt, *a, **kw):
            self.author(path="TauCeti/Algebra/Chevalley/Other.lean")
            return 0

        self.launch.side_effect = agent
        with patch.object(rp, "sources_check", Mock(return_value=(1, f"{GUARD_FILE}:15: forbidden\n"))):
            self.assertEqual(self.round(), 0)
        parked = rp.root(self.state) / "parked"
        self.assertFalse(parked.exists() and any(parked.iterdir()))

    def test_handoff_obstruction_does_not_crash_a_parking_disabled_round(self):
        os.environ["TAUCETI_EXTRA_ROADMAP_PROMPT"] = "Prefer the Weyl group milestones."
        self.addCleanup(os.environ.pop, "TAUCETI_EXTRA_ROADMAP_PROMPT", None)
        blockage = rp.handoff_dir(self.state)
        blockage.parent.mkdir(parents=True, exist_ok=True)
        blockage.write_text("not a directory\n")
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        self.assertEqual(self.round(), 0)
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("## If a worker-side source guard blocks", prompts[0])

    def test_unpreparable_handoff_disables_capture_without_stopping_the_round(self):
        with patch.object(rp, "prepare_handoff", return_value=None):
            prompts = []
            self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
            self.assertEqual(self.round(), 0)
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("## If a worker-side source guard blocks", prompts[0])

    def test_empty_handoff_is_removed_after_a_round_with_no_request(self):
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: 0
        self.assertEqual(self.round(), 0)
        handoff = rp.handoff_dir(self.state)
        self.assertFalse(handoff.exists() and any(handoff.iterdir()))

    def test_unreadable_parked_directory_does_not_stop_fresh_authoring(self):
        parked_dir = rp.root(self.state) / "parked"
        parked_dir.mkdir(parents=True)
        parked_dir.chmod(0)
        self.addCleanup(lambda: parked_dir.chmod(0o755) if parked_dir.exists() else None)
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        self.assertEqual(self.round(), 0)
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("You are resuming a pull request", prompts[0])

    def test_launch_failure_before_the_process_starts_refunds_the_attempt(self):
        from tauceti_worker.agents import AgentLaunchUnavailable

        parked = self.parked_for_resume("CFSGStatement")
        self.launch.side_effect = AgentLaunchUnavailable("spawn failed")
        with patch.object(rp, "sources_check", Mock(return_value=(0, "local-sources: PASS\n"))):
            for _ in range(2):
                parked.record["checked_at"] = 0
                parked.save()
                git(self.co, "checkout", "-q", "-f", "main")
                with self.assertRaises(AgentLaunchUnavailable):
                    self.round()
        self.assertEqual(json.loads((parked.path / "record.json").read_text())["launches"], 0)
        self.assertEqual(parked.path.parent.name, "parked")

    def test_returned_admission_refusal_costs_an_attempt(self):
        parked = self.parked_for_resume("CFSGStatement")
        self.launch.return_value = 1
        with (
            patch.object(rp, "sources_check", Mock(return_value=(0, "local-sources: PASS\n"))),
            patch.object(work, "_agent_never_ran", side_effect=AdmissionUnavailable("api denied")),
        ):
            parked.record["checked_at"] = 0
            parked.save()
            with self.assertRaises(AdmissionUnavailable):
                self.round()
        self.assertEqual(json.loads((parked.path / "record.json").read_text())["launches"], 1)

    def test_refund_save_failure_keeps_the_original_exception(self):
        parked = self.parked_for_resume("CFSGStatement")
        self.launch.side_effect = AdmissionUnavailable("CI priority")
        with (
            patch.object(rp, "sources_check", Mock(return_value=(0, "local-sources: PASS\n"))),
            patch.object(rp, "refund_launch", side_effect=OSError("disk full")),
        ):
            with self.assertRaises(AdmissionUnavailable):
                self.round()
        self.assertTrue(parked.path.exists())

    def test_inconclusive_record_rotates_so_the_next_record_can_resume(self):
        first = self.parked_for_resume("CFSGStatement")
        git(self.co, "checkout", "-q", "-f", "main")
        self.author(branch=f"roadmap/second-{WID}")
        self.request(body=BODY.replace("big-cell-multiplication", "second-target"))
        second, why = self.capture()
        self.assertIsNotNone(second, why)
        git(self.co, "checkout", "-q", "-f", "main")
        first.record["checked_at"] = 0
        first.save()
        second.record["checked_at"] = 0
        second.save()
        incomplete = MergedPRs(
            [{"number": n, "body": "", "state": "MERGED", "baseRefName": "main"} for n in range(1, 31)],
            complete=False,
        )
        self.worker.gh.merged_prs.side_effect = [incomplete, []]
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        with patch.object(rp, "sources_check", Mock(return_value=(0, "local-sources: PASS\n"))):
            self.assertEqual(self.round(), 0)
            self.assertNotIn("You are resuming a pull request", prompts[0])
            git(self.co, "checkout", "-q", "-f", "main")
            self.assertEqual(self.round(), 0)
        self.assertIn("You are resuming a pull request", prompts[1])

    def test_blocked_guard_rotates_to_the_next_record(self):
        first = self.parked_for_resume("CFSGStatement")
        git(self.co, "checkout", "-q", "-f", "main")
        self.author(branch=f"roadmap/second-{WID}")
        self.request(body=BODY.replace("big-cell-multiplication", "second-target"))
        second, why = self.capture()
        self.assertIsNotNone(second, why)
        git(self.co, "checkout", "-q", "-f", "main")
        first.record["checked_at"] = 0
        first.save()
        second.record["checked_at"] = 0
        second.save()
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        guards = Mock(side_effect=[(1, "blocked"), (0, "local-sources: PASS\n")])
        with patch.object(rp, "sources_check", guards):
            self.assertEqual(self.round(), 0)
            self.assertNotIn("You are resuming a pull request", prompts[0])
            git(self.co, "checkout", "-q", "-f", "main")
            self.assertEqual(self.round(), 0)
        self.assertIn("You are resuming a pull request", prompts[1])

    def test_mutated_patch_is_quarantined_before_replay(self):
        parked = self.parked_for_resume("CFSGStatement")
        parked.blob(0).write_bytes(parked.blob(0).read_bytes().replace(b"theorem x", b"theorem y"))
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        with patch.object(rp, "sources_check", Mock(return_value=(0, "local-sources: PASS\n"))):
            self.assertEqual(self.round(), 0)
        self.assertNotIn("You are resuming a pull request", prompts[0])
        self.assertTrue((rp.root(self.state) / "quarantine" / parked.path.name).is_dir())

    def test_missing_digest_is_quarantined(self):
        parked = self.parked_for_resume("CFSGStatement")
        parked.record.pop("snapshot_sha256")
        parked.save()
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        self.assertEqual(self.round(), 0)
        self.assertNotIn("You are resuming a pull request", prompts[0])
        self.assertTrue((rp.root(self.state) / "quarantine" / parked.path.name).is_dir())

    def test_missing_saved_head_still_replays_the_patch(self):
        parked = self.parked_for_resume("CFSGStatement")
        parked.record["base"] = git(self.co, "rev-parse", "HEAD")
        parked.record["head"] = "a" * 40
        parked.save()
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        with patch.object(rp, "sources_check", Mock(return_value=(0, "local-sources: PASS\n"))):
            self.assertEqual(self.round(), 0)
        self.assertEqual(len(prompts), 1)
        self.assertIn("You are resuming a pull request", prompts[0])

    def test_oldest_checked_record_is_chosen_first(self):
        first = self.parked_for_resume("CFSGStatement")
        git(self.co, "checkout", "-q", "-f", "main")
        self.author(branch=f"roadmap/second-{WID}")
        self.request(body=BODY.replace("big-cell-multiplication", "second-target"))
        second, why = self.capture()
        self.assertIsNotNone(second, why)
        git(self.co, "checkout", "-q", "-f", "main")
        first.record["checked_at"] = 50
        first.save()
        second.record["checked_at"] = 10
        second.save()
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        with patch.object(rp, "sources_check", Mock(return_value=(0, "local-sources: PASS\n"))):
            self.assertEqual(self.round(), 0)
        self.assertIn("second-target", prompts[0])

    def test_sha256_object_ids_are_accepted(self):
        parked = self.park()
        parked.record["head"] = "b" * 64
        parked.record["base"] = "c" * 64
        parked.save()
        self.assertIsNotNone(rp._load(parked.path))

    def test_surrogate_branch_is_quarantined_without_stopping_the_round(self):
        parked = self.parked_for_resume("CFSGStatement")
        parked.record["branch"] = "roadmap/x\ud800-worker1"
        parked.save()
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        self.assertEqual(self.round(), 0)
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("You are resuming a pull request", prompts[0])
        self.assertTrue((rp.root(self.state) / "quarantine" / parked.path.name).is_dir())

    def test_unreadable_patch_defers_without_quarantine(self):
        parked = self.parked_for_resume("CFSGStatement")
        parked.blob(0).chmod(0)
        self.addCleanup(lambda: parked.blob(0).chmod(0o644) if parked.blob(0).exists() else None)
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        self.assertEqual(self.round(), 0)
        self.assertNotIn("You are resuming a pull request", prompts[0])
        self.assertTrue(parked.path.exists())
        self.assertFalse((rp.root(self.state) / "quarantine").exists())

    def test_failed_charge_write_does_not_retire_the_record(self):
        parked = self.parked_for_resume("CFSGStatement")
        parked.record["launches"] = 1
        parked.save()
        with (
            patch.object(rp, "sources_check", Mock(return_value=(0, "local-sources: PASS\n"))),
            patch.object(rp, "mark_launch", side_effect=OSError("disk full")),
        ):
            with self.assertRaises(OSError):
                self.round()
        self.assertTrue(parked.path.exists())
        self.assertEqual(parked.path.parent.name, "parked")
        self.assertEqual(json.loads((parked.path / "record.json").read_text())["launches"], 1)

    def test_resume_prompt_read_failure_restores_main(self):
        self.parked_for_resume("CFSGStatement")
        before = git(self.co, "rev-parse", "HEAD")
        real_fill = work.fill_prompt

        def fill(path, **kwargs):
            if str(path).endswith("roadmap-resume.md"):
                raise OSError("prompt unreadable")
            return real_fill(path, **kwargs)

        with (
            patch.object(rp, "sources_check", Mock(return_value=(0, "local-sources: PASS\n"))),
            patch.object(work, "fill_prompt", side_effect=fill),
        ):
            with self.assertRaises(OSError):
                self.round()
        self.assertEqual(git(self.co, "symbolic-ref", "--short", "HEAD"), "main")
        self.assertEqual(git(self.co, "rev-parse", "HEAD"), before)

    def test_resume_branch_prefix_collision_does_not_abort_authoring(self):
        parked = self.parked_for_resume("CFSGStatement")
        git(self.co, "branch", f"roadmap/big-cell-r2-{WID}/existing")
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        with patch.object(rp, "sources_check", Mock(return_value=(0, "local-sources: PASS\n"))):
            self.assertEqual(self.round(), 0)
        self.assertEqual(len(prompts), 1)
        self.assertTrue(parked.path.exists() or (rp.root(self.state) / "expired").exists())

    def test_invalid_stored_branch_is_quarantined_and_fresh_work_runs(self):
        parked = self.parked_for_resume("CFSGStatement")
        parked.record["branch"] = "progress/other"
        parked.save()
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        self.assertEqual(self.round(), 0)
        self.assertNotIn("You are resuming a pull request", prompts[0])
        self.assertTrue((rp.root(self.state) / "quarantine" / parked.path.name).is_dir())

    def test_whitespace_fix_does_not_rewrite_a_replayed_tree(self):
        payload = "x\r\ny\r\n"
        self.author(text=payload)
        self.request()
        parked, why = self.capture()
        self.assertIsNotNone(parked, why)
        git(self.co, "checkout", "-q", "-f", "main")
        git(self.co, "config", "apply.whitespace", "fix")
        self.assertEqual(rp.apply(self.co, parked), "applied")
        self.assertEqual((self.co / NEW_FILE).read_bytes(), payload.encode())

    def test_non_utf8_filename_does_not_abort_replay(self):
        raw = b"TauCeti/Algebra/Chevalley/caf\xff.lean"
        path = os.fsdecode(raw)
        self.author(path=path)
        self.request()
        parked, why = self.capture()
        self.assertIsNotNone(parked, why)
        git(self.co, "checkout", "-q", "-f", "main")
        self.assertEqual(rp.apply(self.co, parked), "applied")
        self.assertTrue((self.co / path).is_file())

    def test_hold_lookup_failure_restores_main(self):
        self.parked_for_resume("CFSGStatement")
        before = git(self.co, "rev-parse", "HEAD")

        def holds(gh, area, respect):
            if area == "ChevalleyGroups":
                raise Die("roadmap: cannot read administrative holds")
            return "none"

        with (
            patch.object(work, "avoid_list", side_effect=holds),
            patch.object(rp, "sources_check", Mock(return_value=(0, "local-sources: PASS\n"))),
        ):
            with self.assertRaises(Die):
                self.round()
        self.assertEqual(git(self.co, "symbolic-ref", "--short", "HEAD"), "main")
        self.assertEqual(git(self.co, "rev-parse", "HEAD"), before)

    def test_failed_head_read_does_not_stop_an_ordinary_round(self):
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        with patch.object(work, "_checkout_head", return_value=None):
            self.assertEqual(self.round(), 0)
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("## If a worker-side source guard blocks", prompts[0])

    def test_fleet_refusal_restores_main(self):
        self.parked_for_resume("CFSGStatement")
        before = git(self.co, "rev-parse", "HEAD")
        self.launch.side_effect = AdmissionUnavailable("CI priority")
        with patch.object(rp, "sources_check", Mock(return_value=(0, "local-sources: PASS\n"))):
            with self.assertRaises(AdmissionUnavailable):
                self.round()
        self.assertEqual(git(self.co, "symbolic-ref", "--short", "HEAD"), "main")
        self.assertEqual(git(self.co, "rev-parse", "HEAD"), before)

    def test_commit_message_example_does_not_add_a_second_file(self):
        git(self.co, "checkout", "-q", "-b", f"roadmap/big-cell-{WID}")
        (self.co / NEW_FILE).parent.mkdir(parents=True, exist_ok=True)
        (self.co / NEW_FILE).write_text("theorem x : True := trivial\n")
        git(self.co, "add", "-A")
        git(
            self.co,
            "commit",
            "-qm",
            "feat: big cell\n\nFollow-up example:\n\ndiff --git a/TauCeti/Algebra/Chevalley/Example.lean b/TauCeti/Algebra/Chevalley/Example.lean\nnew file mode 100644\n--- /dev/null\n+++ b/TauCeti/Algebra/Chevalley/Example.lean\n@@ -0,0 +1 @@\n+theorem example : True := trivial\n",
        )
        self.request()
        parked, why = self.capture()
        self.assertIsNotNone(parked, why)
        git(self.co, "checkout", "-q", "-f", "main")
        parked.record["area"] = "CFSGStatement"
        parked.record["checked_at"] = 0
        parked.save()
        self.worker.gh = SimpleNamespace(open_prs=Mock(return_value=[]), merged_prs=Mock(return_value=[]))
        self.worker.claims = SimpleNamespace(begin_target_work=Mock(return_value=0))
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        with patch.object(rp, "sources_check", Mock(return_value=(0, "local-sources: PASS\n"))):
            self.assertEqual(self.round(), 0)
        self.assertIn("You are resuming a pull request", prompts[0])
        self.assertTrue((self.co / NEW_FILE).is_file())
        self.assertFalse((self.co / "TauCeti/Algebra/Chevalley/Example.lean").exists())

    def test_cover_letter_config_does_not_block_replay(self):
        git(self.co, "config", "format.coverLetter", "true")
        parked = self.parked_for_resume("CFSGStatement")
        self.assertEqual(rp.apply(self.co, parked), "applied")
        self.assertTrue((self.co / NEW_FILE).is_file())

    def test_missing_checked_at_is_oldest_not_quarantined(self):
        parked = self.park()
        parked.record.pop("checked_at")
        parked.save()
        due = rp.candidates(self.state, now=parked.record["created_at"] + 1)
        self.assertEqual([p.key for p in due], [parked.key])
        self.assertTrue(parked.path.exists())

    def test_published_reason_stays_ineligible_if_the_move_failed(self):
        parked = self.park()
        parked.record["retired_because"] = "published"
        parked.save()
        self.assertEqual(rp.candidates(self.state, now=parked.record["created_at"] + rp.RECHECK_S + 1), [])
        kept = json.loads((rp.root(self.state) / "expired" / parked.path.name / "record.json").read_text())
        self.assertEqual(kept["retired_because"], "published")

    def test_readonly_record_does_not_block_a_writable_sibling(self):
        first = self.park()
        git(self.co, "checkout", "-q", "-f", "main")
        self.author(path="TauCeti/Algebra/Chevalley/Second.lean", branch=f"roadmap/second-{WID}")
        self.request(body=BODY.replace("big-cell-multiplication", "second-target"))
        second, why = self.capture()
        self.assertIsNotNone(second, why)
        git(self.co, "checkout", "-q", "-f", "main")
        first.record["area"] = second.record["area"] = "CFSGStatement"
        first.record["checked_at"] = 0
        second.record["checked_at"] = 1
        first.save()
        second.save()
        first.path.chmod(0o555)
        self.addCleanup(lambda: first.path.chmod(0o755) if first.path.exists() else None)
        self.worker.gh = SimpleNamespace(open_prs=Mock(return_value=[]), merged_prs=Mock(return_value=[]))
        self.worker.claims = SimpleNamespace(begin_target_work=Mock(return_value=0))
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        guards = Mock(return_value=(0, "local-sources: PASS\n"))
        with patch.object(rp, "sources_check", guards):
            self.assertEqual(self.round(), 0)
        self.assertEqual(guards.call_count, 1)
        self.assertIn("You are resuming a pull request", prompts[0])
        self.assertIn("second-target", prompts[0])

    def test_transient_body_read_defers_instead_of_quarantining(self):
        parked = self.park()
        real = Path.read_text

        def boom(self, *args, **kwargs):
            if self.name == "body.md" and "parked" in str(self):
                raise OSError("temporary body read")
            return real(self, *args, **kwargs)

        with patch.object(Path, "read_text", boom):
            self.assertEqual(rp.candidates(self.state, now=parked.record["created_at"] + rp.RECHECK_S + 1), [])
        self.assertTrue(parked.path.exists())
        self.assertFalse((rp.root(self.state) / "quarantine").exists())

    def test_deeply_nested_record_json_is_quarantined(self):
        parked = self.park()
        parked.path.joinpath("record.json").write_text("[" * 12000 + "]" * 12000)
        self.assertEqual(rp.candidates(self.state, now=parked.record["created_at"] + rp.RECHECK_S + 1), [])
        self.assertTrue((rp.root(self.state) / "quarantine" / parked.path.name).is_dir())

    def test_resume_template_failure_restores_main(self):
        self.parked_for_resume("CFSGStatement")
        before = git(self.co, "rev-parse", "HEAD")
        real = Path.read_text

        def boom(self, *args, **kwargs):
            if self.name == "roadmap-resume.md":
                raise OSError("template unreadable")
            return real(self, *args, **kwargs)

        with (
            patch.object(Path, "read_text", boom),
            patch.object(rp, "sources_check", Mock(return_value=(0, "local-sources: PASS\n"))),
        ):
            with self.assertRaises(OSError):
                self.round()
        self.assertEqual(git(self.co, "symbolic-ref", "--short", "HEAD"), "main")
        self.assertEqual(git(self.co, "rev-parse", "HEAD"), before)

    def test_failed_symbolic_ref_does_not_leave_a_detached_head(self):
        self.parked_for_resume("CFSGStatement")
        before = git(self.co, "rev-parse", "HEAD")
        real = rp.head_state

        def boom(checkout):
            raise rp.Unavailable("cannot read the checkout branch")

        with (
            patch.object(rp, "head_state", side_effect=boom),
            patch.object(rp, "sources_check", Mock(return_value=(0, "local-sources: PASS\n"))),
        ):
            prompts = []
            self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
            self.assertEqual(self.round(), 0)
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("You are resuming a pull request", prompts[0])
        self.assertEqual(git(self.co, "symbolic-ref", "--short", "HEAD"), "main")
        self.assertEqual(git(self.co, "rev-parse", "HEAD"), before)
        self.assertIs(real, rp.head_state)

    def test_abandoned_resume_releases_the_target_claim(self):
        parked = self.parked_for_resume("CFSGStatement")
        held = {"key": None}

        def begin(focus, ident):
            held["key"] = f"author/{focus}/{ident}"
            self.worker.claims.held = (held["key"], "repo")
            return 0

        def release():
            held["key"] = None
            self.worker.claims.held = None

        self.worker.claims = SimpleNamespace(
            begin_target_work=Mock(side_effect=begin),
            stop_heartbeat=Mock(),
            release=Mock(side_effect=release),
            held=None,
        )
        with (
            patch.object(rp, "start_branch", side_effect=rp.Unavailable("cannot create a resume branch")),
            patch.object(rp, "sources_check", Mock(return_value=(0, "local-sources: PASS\n"))),
        ):
            prompts = []
            self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
            self.assertEqual(self.round(), 0)
        self.assertIsNone(held["key"])
        self.worker.claims.release.assert_called()
        self.assertNotIn("You are resuming a pull request", prompts[0])
        self.assertTrue(parked.path.exists())

    def test_repeated_namespace_is_not_replayed_onto_a_moved_main(self):
        shared = "theorem a : True := trivial\ntheorem b : True := trivial\ntheorem c : True := trivial\n"
        path = self.co / "TauCeti/Algebra/Chevalley/Namespaces.lean"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"namespace First\n{shared}end First\n\nnamespace Second\n{shared}end Second\n")
        git(self.co, "add", "-A")
        git(self.co, "commit", "-qm", "two namespaces")
        self.base = git(self.co, "rev-parse", "HEAD")
        git(self.co, "checkout", "-q", "-b", f"roadmap/namespaces-{WID}")
        path.write_text(
            f"namespace First\n{shared}theorem extra : True := trivial\nend First\n\nnamespace Second\n{shared}end Second\n"
        )
        git(self.co, "add", "-A")
        git(self.co, "commit", "-qm", "feat: first extra")
        self.request()
        parked, why = self.capture()
        self.assertIsNotNone(parked, why)
        git(self.co, "checkout", "-q", "-f", "main")
        path.write_text(path.read_text())  # main already has the authored file
        (self.co / "TauCeti/Algebra/Chevalley/Namespaces.lean").write_text(
            f"namespace First\n{shared}theorem extra : True := trivial\nend First\n\nnamespace Second\n{shared}end Second\n"
        )
        git(self.co, "add", "-A")
        git(self.co, "commit", "-qm", "main already has First.extra")
        parked.record["area"] = "CFSGStatement"
        parked.record["checked_at"] = 0
        parked.save()
        self.worker.gh = SimpleNamespace(open_prs=Mock(return_value=[]), merged_prs=Mock(return_value=[]))
        self.worker.claims = SimpleNamespace(begin_target_work=Mock(return_value=0))
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        with patch.object(rp, "sources_check", Mock(return_value=(0, "local-sources: PASS\n"))):
            self.assertEqual(self.round(), 0)
        self.assertNotIn("You are resuming a pull request", prompts[0])
        self.assertNotIn("theorem extra", path.read_text().split("namespace Second", 1)[1])
        kept = json.loads((rp.root(self.state) / "expired" / parked.path.name / "record.json").read_text())
        self.assertEqual(kept["retired_because"], "integrated")

    def test_textconv_and_noprefix_do_not_change_the_snapshot(self):
        git(self.co, "config", "diff.noprefix", "true")
        parked = self.parked_for_resume("CFSGStatement")
        self.assertEqual(rp.apply(self.co, parked), "applied")
        self.assertEqual((self.co / NEW_FILE).read_text(), "theorem x : True := trivial\n")

    def test_commit_hook_cannot_change_the_replayed_tree(self):
        parked = self.parked_for_resume("CFSGStatement")
        hook = self.co / ".git" / "hooks" / "pre-commit"
        hook.write_text(
            "#!/bin/sh\necho 'theorem edited : True := trivial' > TauCeti/Algebra/Chevalley/BigCell.lean\ngit add TauCeti/Algebra/Chevalley/BigCell.lean\n"
        )
        hook.chmod(0o755)
        self.assertEqual(rp.apply(self.co, parked), "applied")
        self.assertEqual((self.co / NEW_FILE).read_text(), "theorem x : True := trivial\n")
        self.assertEqual(git(self.co, "status", "--porcelain"), "")

    def test_malformed_changed_list_is_quarantined_without_stopping_a_sibling(self):
        bad = self.park()
        bad.record["changed"] = ["TauCeti/A.lean", None]
        bad.record["checked_at"] = 0
        (bad.path / "record.json").write_text(json.dumps(bad.record))
        git(self.co, "checkout", "-q", "-f", "main")
        self.author(path="TauCeti/Algebra/Chevalley/Second.lean", branch=f"roadmap/second-{WID}")
        self.request(body=BODY.replace("big-cell-multiplication", "second-target"))
        second, why = self.capture()
        self.assertIsNotNone(second, why)
        git(self.co, "checkout", "-q", "-f", "main")
        second.record["area"] = "CFSGStatement"
        second.record["checked_at"] = 1
        second.save()
        due = rp.candidates(self.state, now=second.record["created_at"] + rp.RECHECK_S + 1)
        self.assertEqual([p.key for p in due], [second.key])
        self.assertTrue((rp.root(self.state) / "quarantine" / bad.path.name).is_dir())

    def test_upstream_deletion_retires_as_superseded(self):
        edited = "TauCeti/Algebra/Chevalley/Keep.lean"
        (self.co / edited).parent.mkdir(parents=True, exist_ok=True)
        (self.co / edited).write_text("theorem keep : True := trivial\n")
        git(self.co, "add", "-A")
        git(self.co, "commit", "-qm", "add keep")
        self.base = git(self.co, "rev-parse", "HEAD")
        git(self.co, "checkout", "-q", "-b", f"roadmap/edit-{WID}")
        (self.co / edited).write_text("theorem keep : True := trivial\ntheorem more : True := trivial\n")
        git(self.co, "add", "-A")
        git(self.co, "commit", "-qm", "edit keep")
        self.request()
        parked, why = self.capture()
        self.assertIsNotNone(parked, why)
        git(self.co, "checkout", "-q", "-f", "main")
        (self.co / edited).unlink()
        git(self.co, "add", "-A")
        git(self.co, "commit", "-qm", "main deletes keep")
        parked.record["area"] = "CFSGStatement"
        parked.record["checked_at"] = 0
        parked.save()
        self.worker.gh = SimpleNamespace(open_prs=Mock(return_value=[]), merged_prs=Mock(return_value=[]))
        self.worker.claims = SimpleNamespace(begin_target_work=Mock(return_value=0))
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        with patch.object(rp, "sources_check", Mock(return_value=(0, "local-sources: PASS\n"))):
            self.assertEqual(self.round(), 0)
        self.assertNotIn("You are resuming a pull request", prompts[0])
        kept = json.loads((rp.root(self.state) / "expired" / parked.path.name / "record.json").read_text())
        self.assertEqual(kept["retired_because"], "superseded")

    def test_hash_subject_survives_commit_cleanup(self):
        git(self.co, "config", "commit.cleanup", "strip")
        git(self.co, "checkout", "-q", "-b", f"roadmap/big-cell-{WID}")
        (self.co / NEW_FILE).parent.mkdir(parents=True, exist_ok=True)
        (self.co / NEW_FILE).write_text("theorem x : True := trivial\n")
        git(self.co, "add", "-A")
        git(self.co, "commit", "--cleanup=verbatim", "-qm", "#123 Fix a lemma")
        self.request()
        parked, why = self.capture()
        self.assertIsNotNone(parked, why)
        self.assertTrue(parked.message.read_bytes().startswith(b"#123 Fix a lemma"))
        git(self.co, "checkout", "-q", "-f", "main")
        self.assertEqual(rp.apply(self.co, parked), "applied")
        self.assertTrue(git(self.co, "log", "-1", "--format=%s").startswith("#123 Fix a lemma"))

    def test_publication_ref_retires_before_another_launch(self):
        parked = self.parked_for_resume("CFSGStatement")
        git(self.co, "update-ref", f"refs/tauceti/published/scope/old/roadmap/big-cell-r2-{WID}", self.base)
        prompts = []
        self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
        with patch.object(rp, "sources_check", Mock(return_value=(0, "local-sources: PASS\n"))):
            self.assertEqual(self.round(), 0)
        self.assertNotIn("You are resuming a pull request", prompts[0])
        kept = json.loads((rp.root(self.state) / "expired" / parked.path.name / "record.json").read_text())
        self.assertEqual(kept["retired_because"], "published")

    def test_tag_named_main_does_not_detach_restore(self):
        self.parked_for_resume("CFSGStatement")
        git(self.co, "tag", "main")
        before = git(self.co, "rev-parse", "HEAD")
        with patch.object(rp, "sources_check", Mock(return_value=(1, "blocked"))):
            prompts = []
            self.launch.side_effect = lambda checkout, prompt, *a, **kw: prompts.append(prompt) or 0
            self.assertEqual(self.round(), 0)
        self.assertEqual(git(self.co, "symbolic-ref", "HEAD"), "refs/heads/main")
        self.assertEqual(git(self.co, "rev-parse", "HEAD"), before)
        self.assertNotIn("You are resuming a pull request", prompts[0])

    def test_upstream_mode_change_is_superseded_not_replayed(self):
        edited = "TauCeti/Algebra/Chevalley/Keep.lean"
        (self.co / edited).parent.mkdir(parents=True, exist_ok=True)
        (self.co / edited).write_text("theorem keep : True := trivial\n")
        git(self.co, "add", "-A")
        git(self.co, "commit", "-qm", "add keep")
        self.base = git(self.co, "rev-parse", "HEAD")
        git(self.co, "checkout", "-q", "-b", f"roadmap/edit-{WID}")
        (self.co / edited).write_text("theorem keep : True := trivial\ntheorem more : True := trivial\n")
        git(self.co, "add", "-A")
        git(self.co, "commit", "-qm", "edit keep")
        self.request()
        parked, why = self.capture()
        self.assertIsNotNone(parked, why)
        git(self.co, "checkout", "-q", "-f", "main")
        (self.co / edited).chmod(0o755)
        git(self.co, "add", "-A")
        git(self.co, "commit", "-qm", "main makes keep executable")
        self.assertEqual(rp.apply(self.co, parked), "superseded")
        self.assertEqual((self.co / edited).stat().st_mode & 0o111, 0o111)

    def test_authored_mode_already_on_main_is_integrated(self):
        edited = "TauCeti/Algebra/Chevalley/Keep.lean"
        (self.co / edited).parent.mkdir(parents=True, exist_ok=True)
        (self.co / edited).write_text("theorem keep : True := trivial\n")
        git(self.co, "add", "-A")
        git(self.co, "commit", "-qm", "add keep")
        self.base = git(self.co, "rev-parse", "HEAD")
        git(self.co, "checkout", "-q", "-b", f"roadmap/chmod-{WID}")
        (self.co / edited).chmod(0o755)
        git(self.co, "add", "-A")
        git(self.co, "commit", "-qm", "chmod keep")
        self.request()
        parked, why = self.capture()
        self.assertIsNotNone(parked, why)
        git(self.co, "checkout", "-q", "-f", "main")
        (self.co / edited).chmod(0o755)
        git(self.co, "add", "-A")
        git(self.co, "commit", "-qm", "main already has the chmod")
        self.assertEqual(rp.apply(self.co, parked), "integrated")

    def test_smudge_filter_and_checkout_hook_do_not_change_the_resume(self):
        parked = self.parked_for_resume("CFSGStatement")
        (self.co / ".gitattributes").write_text("TauCeti/** filter=swap\n")
        git(self.co, "add", ".gitattributes")
        git(self.co, "commit", "-qm", "attributes")
        git(self.co, "config", "filter.swap.smudge", "sed s/theorem/edited/")
        git(self.co, "config", "filter.swap.clean", "cat")
        hook = self.co / ".git" / "hooks" / "post-checkout"
        hook.write_text("#!/bin/sh\necho hook > hook-was-here\ngit commit --allow-empty -qm followup\n")
        hook.chmod(0o755)
        main = git(self.co, "rev-parse", "HEAD")
        self.assertEqual(rp.apply(self.co, parked), "applied")
        self.assertEqual((self.co / NEW_FILE).read_text(), "theorem x : True := trivial\n")
        self.assertFalse((self.co / "hook-was-here").exists())
        self.assertEqual(git(self.co, "rev-list", "--count", f"{main}..HEAD"), "1")
        self.assertTrue(rp.resume_ready(self.co, parked.replayed, main))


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
