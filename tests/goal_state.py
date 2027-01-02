#!/usr/bin/env python3
"""Work selection on a list with fingerprints: each section's state from the records about it
(tauceti_worker/goal_state.py), without GitHub or model access."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import importlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from tauceti_worker import audit_queue as aq
from tauceti_worker import credits as cr
from tauceti_worker import goal_state as gs
from tauceti_worker import targets as t
from tauceti_worker.config import Die, NoEligibleTarget, NoProgress, TargetsPassedOver
from tauceti_worker.github import GitHubError

work = importlib.import_module("tauceti_worker.work_units")

FP1, FP2, OLD = "1" * 12, "2" * 12, "0" * 12
R1, R2, R3 = "a" * 40, "b" * 40, "c" * 40
POSITIONS = {R1: 1, R2: 2, R3: 3}
GITHUB, FORGE = aq.CONTENT_SOURCE, "forge.invalid/org/lib"

# Reads of GitHub are faked here, but `shared_github_environment` first asks for a login.
os.environ.update(GH_TOKEN="fixture", TAUCETI_REAL_GH=sys.executable)


def goal(mark="[ ]", clauses=""):
    """`Alg.2` needs `Alg.1`, whose saved mark and further clauses are given."""
    return f"""# Goal
<!-- tauceti-targets:v1 -->
<!-- fingerprint-rule: 1 -->

## Alg
- {mark} `Alg.1` — first (fp: {FP1}; needs: none{clauses})
- [ ] `Alg.2` — second (fp: {FP2}; needs: Alg.1)
"""


def body(slug="Alg.1", fp=FP1, partial=False):
    data = {"focus": "Alg", "id": slug}
    if fp is not None:
        data |= {"fp": fp, "fp_rule": 1}
    if partial:
        data["partial"] = True
    return f"<!--tauceti-target:v1 {json.dumps(data)}-->"


def pull(number=10, state="MERGED", **marker):
    return {"number": number, "state": state, "baseRefName": "main", "title": "", "body": body(**marker)}


class Forge:
    """A forge source: `recent` is its listing of landings, `older` what only a search reaches, or how a
    search shows a listed one whose description was edited since, `late` the open ones its open listing
    `opened` leaves out."""

    def __init__(self, recent=(), older=(), opened=(), proves=(), url=None, late=()):
        self.recent, self.older, self.opened, self.proves = list(recent), list(older), list(opened), set(proves)
        self.late = list(late)
        self.reads = []
        if url is not None:
            self.repository = SimpleNamespace(url=url)

    def open_prs(self):
        self.reads.append("open")
        return self.opened

    def merged_prs(self, search, *, limit):
        if "sort:updated-desc" in search:
            self.reads.append("recent")
            return t.MergedPRs(self.recent)
        phrases = t.search_phrases(search)
        self.reads.append("search " + t.search_id(phrases))
        found = {r["number"]: r for r in (*self.recent, *self.older)}
        return [r for r in found.values() if t.body_matches(r["body"], phrases)]

    def open_beyond_listing(self, search):
        return [r for r in self.late if t.body_matches(r["body"], t.search_phrases(search))]

    def target_queue_landed(self, number, _branch):
        self.reads.append(f"proof {number}")
        return number in self.proves


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="goal-state-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.roadmap = self.tmp / "refs" / "roadmap"
        (self.roadmap / "goals" / "fingerprint-changes").mkdir(parents=True)
        (self.roadmap / "TauCetiRoadmap" / "Alg").mkdir(parents=True)
        self.landed = {(GITHUB, 10): R2}

    def assess(self, *records):
        """(verdict, evidence refs, revision[, fingerprint]) as the records of Alg's ASSESSMENTS.md."""
        text = '<!--tauceti-assessments:v1 {"roadmap":"Alg"}-->\n'
        for n, (verdict, refs, revision, *fp) in enumerate(records):
            record = {
                "id": f"{n:064d}",
                "section": {"focus": "Alg", "id": "Alg.1"},
                "fp": fp[0] if fp else FP1,
                "fp_rule": 1,
                "revision": revision,
                "verdict": verdict,
                "evidence": [{"kind": "marker", "ref": ref} for ref in refs],
            }
            text += f"\n<!--tauceti-assessment:v1 {json.dumps(record)}-->\n"
        (self.roadmap / "TauCetiRoadmap" / "Alg" / "ASSESSMENTS.md").write_text(text)

    def classify(self, kind):
        (self.roadmap / "goals" / "fingerprint-changes" / "x.toml").write_text(
            f'[[section]]\nkey = "Alg.1"\nfrom_fp = "{OLD}"\nto_fp = "{FP1}"\nfp_rule = 1\nkind = "{kind}"\n'
        )

    def convert(self, *pairs):
        (self.roadmap / "goals" / "fingerprint-changes" / "rule-2.toml").write_text(
            "\n".join(
                f'[[conversion]]\nkey = "Alg.1"\nfrom_rule = 1\nfrom_fp = "{was}"\nto_rule = 2\nto_fp = "{now}"\n'
                f'context = "o/l"\nroadmap_commit = "{R1}"\n'
                for was, now in pairs
            )
        )

    def view(self, *sources, listed=None, **options):
        options.setdefault("history", lambda: gs.History(dict(POSITIONS), dict(self.landed)))
        view = gs.View(t.parse_targets(goal() if listed is None else listed), self.roadmap, {}, **options)
        view.observe(sources)
        return view

    def states(self, *sources, **options):
        """The statuses of Alg.1 and of what depends on it, and what a round is offered."""
        live = self.view(*sources, **options).targets()
        try:
            offered = [it.slug for it in t.candidates(live, "auto", [])]
        except NoEligibleTarget:
            offered = []
        return live.find("Alg.1").status, live.find("Alg.1").note, offered


class Evidence(Fixture):
    def test_a_landing_holds_its_section_until_an_assessment_confirms_it(self):
        forge = Forge([pull()])
        self.assertEqual(self.states(forge, listed=V2), ("inflight", "landed", []))
        self.assess(("confirms", ["10"], R3))
        self.assertEqual(self.states(forge, listed=V2), ("done", "", ["Alg.2"]))
        # An audit of the library as it was before the landing says nothing about it.
        self.assess(("confirms", ["10"], R1))
        self.assertEqual(self.states(forge, listed=V2), ("inflight", "landed", []))

    def test_a_landing_completes_its_section_in_v1_until_evidence_says_otherwise(self):
        done = ("done", "", ["Alg.2"])
        for fp in (FP1, OLD, None):
            forge = Forge([pull(fp=fp)])
            with self.subTest(fp=fp):
                self.assess()
                self.assertEqual(self.states(forge), done)
                # A verdict on another landing, or an incomplete one on a text no landing is for.
                self.assess(("rejects", ["11"], R3), ("incomplete", [], R3, "3" * 12))
                self.assertEqual(self.states(forge), done)
                for verdict in ("rejects", "incomplete"):
                    self.assess((verdict, ["10"], R3))
                    self.assertEqual(self.states(forge), ("open", "reopened", ["Alg.1"]))
        # A verdict on the earlier text the landing was made for.
        for verdict in ("rejects", "incomplete"):
            self.assess((verdict, ["10"], R3, OLD))
            self.assertEqual(self.states(Forge([pull(fp=OLD)])), ("open", "earlier-text", ["Alg.1"]))

    def test_a_classified_change_carries_or_ends_what_a_landing_completes_in_v1(self):
        done = ("done", "", ["Alg.2"])
        for kind, fp, expected in (
            ("editorial", OLD, done),
            ("editorial", None, done),
            ("strengthened", FP1, done),
            ("strengthened", OLD, ("open", "earlier-text", ["Alg.1"])),
            ("strengthened", "3" * 12, ("open", "earlier-text", ["Alg.1"])),
            ("strengthened", None, ("inflight", "landed", [])),
        ):
            with self.subTest(kind=kind, fp=fp):
                self.classify(kind)
                self.assertEqual(self.states(Forge([pull(fp=fp)])), expected)

    def test_an_incomplete_verdict_reopens_a_section_and_locks_what_needs_it(self):
        forge = Forge([pull()])
        self.assess(("confirms", ["10"], R2), ("incomplete", ["10"], R3))
        self.assertEqual(self.states(forge), ("open", "reopened", ["Alg.1"]))
        # What landed after the verdict is new material: held for an audit, not unlocked.
        self.landed[(GITHUB, 10)] = R3
        self.assess(("incomplete", [], R2))
        self.assertEqual(self.states(forge), ("inflight", "landed", []))

    def test_a_rejection_removes_the_evidence_it_names_and_no_other(self):
        self.landed[(GITHUB, 11)] = R2
        forge = Forge([pull(10), pull(11)])
        self.assess(("rejects", ["10"], R3))
        self.assertEqual(self.states(forge), ("done", "", ["Alg.2"]))
        self.assertEqual(self.states(forge, listed=V2), ("inflight", "landed", []))
        self.assess(("rejects", ["10", "11"], R3))
        self.assertEqual(self.states(forge), ("open", "reopened", ["Alg.1"]))
        self.assess(("rejects", ["10"], R3), ("confirms", ["11"], R3))
        self.assertEqual(self.states(forge), ("done", "", ["Alg.2"]))

    def test_what_completed_nothing_before_completes_nothing_in_v1(self):
        for listed, row in (
            (None, pull(fp=None, partial=True)),
            (goal(clauses="; partial: #10"), pull(fp=None)),
            (None, {**pull(fp=None), "baseRefName": "release"}),
            (None, pull(fp=None, state="CLOSED")),
        ):
            self.assertEqual(self.states(Forge([row]), listed=listed), ("open", "", ["Alg.1"]))
        held = goal("[~]", "; held: route choice")
        self.assertEqual(self.states(Forge([pull(fp=None)]), listed=held), ("inflight", "landed", []))

    def test_an_editorial_change_carries_completion_and_a_strengthened_one_reopens(self):
        forge = Forge([pull(fp=OLD)])
        self.assess(("confirms", ["10"], R3, OLD))
        self.assertEqual(self.states(forge, listed=V2), ("open", "earlier-text", ["Alg.1"]))
        self.classify("editorial")
        self.assertEqual(self.states(forge, listed=V2), ("done", "", ["Alg.2"]))
        self.classify("strengthened")
        self.assertEqual(self.states(forge, listed=V2), ("open", "earlier-text", ["Alg.1"]))

    def test_changes_recorded_under_rule_1_decide_a_list_of_rule_2(self):
        now, forge = "3" * 12, Forge([pull(fp=OLD)])
        listed = goal().replace("rule: 1", "rule: 2").replace(FP1, now)
        self.convert((FP1, now))
        for kind, saved, expected in (
            ("editorial", "v2", ("inflight", "landed", [])),
            ("strengthened", "v1", ("open", "earlier-text", ["Alg.1"])),
            ("editorial", "v1", ("done", "", ["Alg.2"])),
        ):
            with self.subTest(kind=kind, saved=saved):
                self.classify(kind)
                self.assertEqual(self.states(forge, listed=listed.replace("targets:v1", f"targets:{saved}")), expected)
        # A record nothing converts is named in the log, in the form the converter reads.
        self.convert()
        with patch.object(gs, "log") as log:
            self.states(forge, listed=listed)
        self.assertIn(f"Alg.1 {OLD} -", " ".join(c.args[0] for c in log.call_args_list))

    def test_partial_excused_and_other_branch_landings_count_for_nothing(self):
        other = {**pull(), "baseRefName": "release"}
        for listed, row in ((None, pull(partial=True)), (goal(clauses="; partial: #10"), pull()), (None, other)):
            self.assertEqual(self.states(Forge([row]), listed=listed), ("open", "", ["Alg.1"]))

    def test_an_open_pull_request_holds_its_section(self):
        self.assertEqual(self.states(Forge(opened=[pull(state="OPEN", partial=True)])), ("inflight", "", []))

    def test_a_held_section_is_released_by_evidence_and_by_nothing_else(self):
        held = goal("[~]", "; held: route choice")
        self.assertEqual(self.states(Forge(), listed=held), ("inflight", "", []))
        self.assertEqual(self.states(Forge([pull(fp=OLD)]), listed=held)[0], "inflight")
        self.assertEqual(self.states(Forge([pull()]), listed=held), ("done", "", ["Alg.2"]))
        held = V2.replace("[ ] `Alg.1`", "[~] `Alg.1`").replace("needs: none", "held: route choice; needs: none")
        self.assertEqual(self.states(Forge([pull()]), listed=held), ("inflight", "landed", []))
        self.assess(("confirms", ["10"], R3))
        self.assertEqual(self.states(Forge([pull()]), listed=held), ("done", "", ["Alg.2"]))


class SavedMarks(Fixture):
    """A v1 list's `[x]`, which records neither its basis nor the text it was made for."""

    def test_a_saved_mark_counts_until_an_assessment_of_the_current_text_says_otherwise(self):
        marked = goal("[x]")
        done = ("done", "", ["Alg.2"])
        self.assertEqual(self.states(Forge(), listed=marked), done)
        for records, expected in (
            ([("not-assessed", [], R3)], done),
            ([("incomplete", [], R3, OLD)], done),
            ([("incomplete", [], R3)], ("open", "", ["Alg.1"])),
            ([("rejects", ["10"], R3)], ("open", "", ["Alg.1"])),
            ([("rejects", ["10"], R3), ("confirms", ["11"], R3)], done),
        ):
            with self.subTest(records=records):
                self.assess(*records)
                self.landed[(GITHUB, 11)] = R2
                forge = Forge([pull(11)] if len(records) == 2 else [])
                self.assertEqual(self.states(forge, listed=marked), expected)

    def test_an_archived_section_is_done_whatever_is_said_of_it(self):
        self.assess(("incomplete", [], R3))
        listed = goal("[x]", "; archived: Completed/Alg")
        self.assertEqual(self.states(Forge(), listed=listed), ("done", "", ["Alg.2"]))


def unsaved(*lines):
    """A v2 list with these items under Alg."""
    return "<!-- tauceti-targets:v2 -->\n<!-- fingerprint-rule: 1 -->\n\n## Alg\n" + "".join(f"- {x}\n" for x in lines)


V2 = unsaved(f"[ ] `Alg.1` — first (fp: {FP1}; needs: none)", f"[ ] `Alg.2` — second (fp: {FP2}; needs: Alg.1)")


def v1_reader(text, merged):
    """The parts of the reader before format v2 that decide what a merged marker does: refuse a file
    without the v1 marker; else a `[x]` or a merged complete marker on the base makes an item done,
    and an open item whose needs are all done is offered."""
    if not re.search(r"<!--\s*tauceti-targets:v1\s*-->", text):
        raise ValueError("the file lacks the `<!-- tauceti-targets:v1 -->` marker, so it is not a target list")
    items = re.findall(r"^- \[([ x~])\] `([^`]+)`.*needs: ([^);]+)", text, re.M)
    done = {slug for mark, slug, _ in items if mark == "x"}
    for row in merged:
        for data in map(json.loads, re.findall(r"<!--tauceti-target:v1 (\{.*?\})-->", row["body"])):
            if data.get("partial") is not True and row["state"] == "MERGED" and row["baseRefName"] == "main":
                done.add(data["id"])
    offered = [s for m, s, needs in items if m == " " and s not in done and (needs == "none" or needs in done)]
    return done, offered


class FormatV2(Fixture):
    """`tauceti-targets:v2`: a list that saves no completion."""

    def test_two_generations_read_a_rejected_landing_and_its_dependant(self):
        landing = pull()
        self.assess(("rejects", ["10"], R3))
        # The old reader takes the merged marker for completion and hands out the dependant.
        self.assertEqual(v1_reader(goal(), [landing]), ({"Alg.1"}, ["Alg.2"]))
        with self.assertRaisesRegex(ValueError, "is not a target list"):
            v1_reader(V2, [landing])
        for listed in (goal(), V2):
            self.assertEqual(self.states(Forge([landing]), listed=listed), ("open", "reopened", ["Alg.1"]))
        # An old marker without a basis, which the old reader also takes for completion.
        self.assess()
        old = pull(fp=None)
        self.assertEqual(v1_reader(goal(), [old])[1], ["Alg.2"])
        self.assertEqual(self.states(Forge([old]), listed=V2), ("inflight", "landed", []))

    def test_state_comes_from_evidence_alone(self):
        self.assertEqual(t.parse_targets(V2).version, 2)
        self.assertEqual(t.parse_targets(goal()).version, 1)
        self.assertEqual(self.states(Forge(), listed=V2), ("open", "", ["Alg.1"]))
        self.assess(("confirms", ["10"], R3))
        self.assertEqual(self.states(Forge([pull()]), listed=V2), ("done", "", ["Alg.2"]))
        archived = V2.replace("[ ] `Alg.1`", "[x] `Alg.1`").replace(
            "needs: none", "archived: Completed/Alg; needs: none"
        )
        self.assertEqual(self.states(Forge(), listed=archived), ("done", "", ["Alg.2"]))

    def test_saved_completion_and_missing_fingerprints_are_refused(self):
        fp = f"fp: {FP1}"
        for line, why in (
            (f"[x] `Alg.1` — a ({fp})", "without an `archived:` clause"),
            (f"[~] `Alg.1` — a ({fp})", "without a `held:` clause"),
            (f"[ ] `Alg.1` — a ({fp}; held: route)", "with a `held:` or `archived:` clause"),
            (f"[ ] `Alg.1` — a ({fp}; partial: #17)", "has a `partial:` clause"),
            ("[ ] `Alg.1` — a (needs: none)", "has no `fp:` clause"),
        ):
            with self.subTest(line=line), self.assertRaisesRegex(Die, f"Alg.1 .*{why}"):
                t.parse_targets(unsaved(line))
        with self.assertRaisesRegex(Die, "no `fingerprint-rule` line"):
            t.parse_targets(V2.replace("<!-- fingerprint-rule: 1 -->\n", ""))
        t.parse_targets(
            unsaved(f"[~] `Alg.1` — a ({fp}; held: route)", f"[x] `Alg.2` — b ({fp}; archived: Completed/Alg)")
        )

    def test_an_unknown_or_ambiguous_format_is_refused(self):
        with self.assertRaisesRegex(Die, r"format v3 is not one this worker reads \(v1, v2\); update the worker"):
            t.parse_targets(V2.replace("targets:v2", "targets:v3"))
        with self.assertRaisesRegex(Die, "several formats: v1, v2"):
            t.parse_targets("<!-- tauceti-targets:v1 -->\n" + V2)


class Sources(Fixture):
    def test_landings_of_both_forges_count_and_equal_numbers_stay_apart(self):
        native = Forge([pull(10)], url="https://forge.invalid/org/lib")
        self.assertEqual(self.states(native), ("done", "", ["Alg.2"]))
        # The assessment rejects GitHub's #10, not the Forgejo pull request with its number.
        self.assess(("rejects", ["10"], R3))
        self.assertEqual(self.states(Forge([pull()])), ("open", "reopened", ["Alg.1"]))
        self.assertEqual(self.states(Forge([pull()]), native), ("done", "", ["Alg.2"]))

    def test_queue_proof_is_read_for_evidence_alone_and_once(self):
        rows = [
            pull(10, "CLOSED"),
            pull(11, "CLOSED", partial=True),
            pull(12, "CLOSED", slug="Elsewhere.1"),
            pull(13, "CLOSED"),
        ]
        memory = self.tmp / gs.LANDINGS_FILE
        forge = Forge(rows, proves=[10])
        self.assertEqual(self.states(forge, memory=memory), ("done", "", ["Alg.2"]))
        self.assertEqual([r for r in forge.reads if r.startswith("proof")], ["proof 10", "proof 13"])
        forge = Forge(rows, proves=[10])
        self.states(forge, memory=memory)
        self.assertEqual([r for r in forge.reads if r.startswith("proof")], ["proof 13"])

    def test_a_landing_found_by_search_is_kept_for_later_rounds_and_dropped_when_edited(self):
        memory = self.tmp / gs.LANDINGS_FILE
        self.assess(("confirms", ["10"], R3))
        forge = Forge(older=[pull()])
        self.assertEqual(self.states(forge, memory=memory), ("done", "", ["Alg.2"]))
        self.assertEqual(forge.reads, ["open", "recent", "search Alg.1"])
        later = Forge()
        self.assertEqual(self.states(later, memory=memory), ("done", "", ["Alg.2"]))
        self.assertEqual(later.reads, ["open", "recent"])
        # It counts only in a round that reads the repository that showed it.
        native = Forge(url="https://forge.invalid/org/lib")
        self.assertEqual(self.states(native, memory=memory), ("inflight", "unseen", []))
        edited = Forge([pull(partial=True)])
        self.assertEqual(self.states(edited, memory=memory)[0], "open")
        self.assertEqual(json.loads(memory.read_text())["rows"], [])
        memory.write_text("{")
        self.assertEqual(self.states(Forge(older=[pull()]), memory=memory)[0], "done")

    def test_a_kept_landing_whose_pull_request_is_reopened_is_a_landing_no_more(self):
        closed = pull(state="CLOSED")
        opened, inflight = ("open", "", ["Alg.1"]), ("inflight", "", [])
        self.assess(("confirms", ["10"], R3))
        for rows, expected in (
            ({"opened": [pull(state="OPEN", partial=True)]}, inflight),
            ({"opened": [pull(state="OPEN")]}, inflight),
            # Its description names another item now.
            ({"opened": [pull(state="OPEN", slug="Elsewhere.1")]}, opened),
            # The landed listing, or the item's own search, is from before it was reopened.
            ({"opened": [pull(state="OPEN", partial=True)], "recent": [closed]}, inflight),
            ({"opened": [pull(state="OPEN", partial=True)], "older": [closed]}, inflight),
        ):
            for listed in (goal(), V2):
                with self.subTest(rows=rows, v2=listed == V2):
                    memory = self.tmp / gs.LANDINGS_FILE
                    memory.unlink(missing_ok=True)
                    landed = Forge([closed], proves=[10])
                    self.assertEqual(self.states(landed, listed=listed, memory=memory), ("done", "", ["Alg.2"]))
                    self.assertEqual(len(json.loads(memory.read_text())["rows"]), 1)
                    reopened = Forge(**rows, proves=[10])
                    self.assertEqual(self.states(reopened, listed=listed, memory=memory), expected)
                    self.assertEqual(json.loads(memory.read_text())["rows"], [])
        # A merge cannot be undone, so a merged row is the later one.
        merged = Forge([pull()], opened=[pull(state="OPEN")])
        self.assertEqual(self.states(merged, memory=memory), ("done", "", ["Alg.2"]))

    def test_an_old_landing_is_searched_for_where_it_could_unlock_something(self):
        memory = self.tmp / gs.LANDINGS_FILE
        forge = Forge(older=[pull(fp=None)])
        self.assertEqual(self.states(forge, memory=memory), ("done", "", ["Alg.2"]))
        self.assertEqual(forge.reads, ["open", "recent", "search Alg.1"])
        # A landing kept for a week is searched for again, and dropped when it is no longer found.
        week = gs.time.time() + gs.REVALIDATE_S
        self.assertEqual(self.states(forge, memory=memory, now=week)[0], "done")
        self.assertEqual(forge.reads.count("search Alg.1"), 2)
        self.assertEqual(self.states(Forge(), memory=memory, now=week + gs.REVALIDATE_S)[0], "open")
        # A search that found nothing is not repeated the same day.
        again = Forge()
        self.states(again, memory=memory, now=week + gs.REVALIDATE_S + 60)
        self.assertEqual(again.reads, ["open", "recent"])
        # In a v2 list a landing alone unlocks nothing, so only the item about to be assigned is searched.
        forge = Forge(older=[pull()])
        view = self.view(forge, listed=V2)
        self.assertEqual(forge.reads, ["open", "recent"])
        self.assertIn("is inflight by marker:10", view.settle(view.targets().find("Alg.1")))
        self.assertEqual(forge.reads, ["open", "recent", "search Alg.1"])

    def github(self, *failing, rows=(), older=(), proves=()):
        """The GitHub history of a round that discovers only Forgejo, whose named reads fail: `rows` is
        its listing, `older` what only an item's own search reaches."""

        def reads(name, value):
            return Mock(side_effect=GitHubError("HTTP 401") if name in failing else lambda *a, **k: value(*a))

        def marked(*, limit, search=""):
            if "listing" in failing or (search and "search" in failing):
                raise GitHubError("HTTP 401")
            return list(older if search else rows)

        return t.GitHubMarkerReads(
            SimpleNamespace(
                repo="TauCetiProject/TauCeti",
                target_marker_prs=marked,
                target_queue_landed=reads("proof", lambda number, _branch: number in proves),
                target_queue_landing=reads("proof", lambda n, _branch: {"revision": R2} if n in proves else None),
            )
        )

    def test_a_forgejo_round_goes_on_without_github_and_offers_nothing_it_knows_landed(self):
        native = Forge(url="https://forge.invalid/org/lib")
        opened, unseen = ("open", "", ["Alg.1"]), ("inflight", "unseen", [])
        self.assertEqual(self.states(native, self.github("listing")), opened)
        for listed in (None, V2):
            self.assess(("confirms", ["10"], R3))
            self.assertEqual(self.states(native, self.github("listing"), listed=listed), unseen)
            # A GitHub history that is read and does not show the landing is another matter.
            self.assertEqual(self.states(native, self.github(), listed=listed), opened)
            for later in ("incomplete", "rejects"):
                self.assess(("confirms", ["10"], R2), (later, ["10"], R3))
                self.assertEqual(self.states(native, self.github("listing"), listed=listed)[0], "open")
        # What landed on Forgejo completes its section whatever GitHub does.
        self.assess()
        native.recent = [pull(10)]
        self.assertEqual(self.states(native, self.github("listing")), ("done", "", ["Alg.2"]))

    def test_a_landing_cited_by_its_qualified_key_is_the_one_its_forge_lists(self):
        origin = "git.taucetiproject.org/taucetiproject/tauceti"
        ref = f"forgejo:https://{origin}@1#10"
        self.landed = {(origin, 10): R2}
        native = Forge([pull()], url=f"https://{origin}")
        for listed in (goal(), V2):
            self.assess(("confirms", [ref], R3))
            self.assertEqual(self.states(native, listed=listed), ("done", "", ["Alg.2"]))
            self.assess(("confirms", [ref], R2), ("incomplete", [ref], R3))
            for github in ((), (self.github("listing"),)):
                self.assertEqual(self.states(native, *github, listed=listed), ("open", "reopened", ["Alg.1"]))

    def test_an_unseen_landing_is_judged_by_where_it_and_the_verdicts_are_in_the_history(self):
        native = Forge(url="https://forge.invalid/org/lib")
        opened, unseen = "open", "inflight"
        for landed, records, expected in (
            # The verdict was on the library before the landing, which a later audit confirmed.
            (R2, [("incomplete", [], R1), ("confirms", ["10"], R3)], unseen),
            (R2, [("rejects", ["10"], R1), ("confirms", ["10"], R3)], unseen),
            # It was on a library that held the landing, before the confirmation, with it or after it.
            (R1, [("incomplete", [], R2), ("confirms", ["10"], R3)], opened),
            (R2, [("incomplete", [], R3), ("confirms", ["10"], R3)], opened),
            (R1, [("confirms", ["10"], R2), ("rejects", ["10"], R3)], opened),
            # Another landing's rejection says nothing of this one.
            (R2, [("rejects", ["11"], R3), ("confirms", ["10"], R3)], unseen),
            # A landing the history does not place holds its section, as it would if it were listed.
            (None, [("incomplete", [], R1), ("confirms", ["10"], R3)], unseen),
            (None, [("rejects", ["10"], R1), ("confirms", ["10"], R3)], opened),
        ):
            self.landed = {(GITHUB, 10): landed}
            self.assess(*records)
            for listed in (goal(), V2):
                with self.subTest(landed=landed, records=records, v2=listed == V2):
                    status, note, offered = self.states(native, self.github("listing"), listed=listed)
                    self.assertEqual((status, offered), (expected, ["Alg.1"] if expected == opened else []))
                    self.assertEqual(note == "unseen", expected == unseen)
                    # What the round would make of the landing if GitHub showed it.
                    seen = self.states(native, self.github(rows=[pull()]), listed=listed)
                    self.assertEqual(seen[2] == ["Alg.1"], expected == opened)

    def test_a_rejected_landing_in_a_full_listing_does_not_hide_the_older_confirmed_one(self):
        native = Forge(url="https://forge.invalid/org/lib")
        self.landed = {(GITHUB, 10): R1, (GITHUB, 20): R2}
        self.assess(("rejects", ["20"], R3), ("confirms", ["10"], R3))
        full = [pull(20), *(pull(500 + n, slug=f"Other.{n}") for n in range(t.MERGED_LIMIT - 1))]
        done = ("done", "", ["Alg.2"])

        def found():
            return self.github(rows=full, older=[pull(20), pull(10)])

        for listed in (goal(), V2):
            with self.subTest(v2=listed == V2):
                memory, now = self.tmp / f"{len(listed)}.json", gs.time.time()
                self.assertEqual(self.states(native, found(), listed=listed, memory=memory, now=now), done)
                # A week later the search that finds it again is that same one.
                week = now + gs.REVALIDATE_S
                self.assertEqual(self.states(native, found(), listed=listed, memory=memory, now=week), done)
                # The landings of an item nothing needs are searched for when it is about to be assigned.
                alone = "".join(line for line in listed.splitlines(True) if "`Alg.2`" not in line)
                view = self.view(native, found(), listed=alone)
                item = view.targets().find("Alg.1")
                self.assertEqual((item.status, item.note), ("open", "reopened"))
                self.assertIn("is done by", view.settle(item))
                # When that search fails the landing is unseen; when it finds nothing the section is open.
                broken = self.github("search", rows=full)
                self.assertEqual(self.states(native, broken, listed=listed), ("inflight", "unseen", []))
                absent = self.github(rows=full, older=[pull(20)])
                self.assertEqual(self.states(native, absent, listed=listed), ("open", "reopened", ["Alg.1"]))

    def test_a_queue_landing_whose_proof_cannot_be_read_is_not_offered(self):
        native = Forge(url="https://forge.invalid/org/lib")
        row = {**pull(state="CLOSED"), "title": "[Merged by Bors] - x"}
        self.assertEqual(self.states(native, self.github(rows=[row])), ("open", "", ["Alg.1"]))
        self.assertEqual(self.states(native, self.github("proof", rows=[row])), ("inflight", "unseen", []))
        self.assertEqual(self.states(native, self.github(rows=[row], proves=[10])), ("done", "", ["Alg.2"]))

    def test_a_landing_whose_proof_cannot_be_read_is_judged_as_if_it_had_been(self):
        native = Forge(url="https://forge.invalid/org/lib")
        opened, unseen = ("open", ["Alg.1"]), ("inflight", [])
        for records, fp, expected in (
            ([], FP1, unseen),
            ([("confirms", ["10"], R3)], FP1, unseen),
            ([("rejects", ["10"], R3)], FP1, opened),
            ([("incomplete", [], R3)], FP1, opened),
            ([("confirms", ["10"], R2), ("incomplete", [], R3)], FP1, opened),
            # The verdict is on another landing, or on the library before this one.
            ([("rejects", ["11"], R3)], FP1, unseen),
            ([("incomplete", [], R1)], FP1, unseen),
            # A landing for an earlier text completes the item in a v1 list, and holds nothing in v2.
            ([], OLD, {False: unseen, True: opened}),
            ([("rejects", ["10"], R3, OLD)], OLD, opened),
        ):
            self.assess(*records)
            row = {**pull(state="CLOSED", fp=fp), "title": "[Merged by Bors] - x"}
            for listed in (goal(), V2):
                with self.subTest(records=records, fp=fp, v2=listed == V2):
                    want = expected[listed == V2] if isinstance(expected, dict) else expected
                    status, note, offered = self.states(native, self.github("proof", rows=[row]), listed=listed)
                    self.assertEqual((status, offered), want)
                    # It is offered with the note, and so the prompt, a readable proof gives it.
                    seen = self.states(native, self.github(rows=[row], proves=[10]), listed=listed)
                    self.assertEqual(note, seen[1] if want == opened else "unseen")
                    self.assertEqual(seen[2] == ["Alg.1"], want == opened)

    def test_an_unreadable_proof_holds_the_items_its_pull_request_would_complete_alone(self):
        native = Forge(url="https://forge.invalid/org/lib")
        both = {**pull(state="CLOSED"), "title": "[Merged by Bors] - x", "body": body() + body("Alg.3", "3" * 12)}
        third = f"- [ ] `Alg.3` — third (fp: {'3' * 12}; needs: none)\n"

        def live(github, listed):
            return {it.slug: it.note for it in self.view(native, github, listed=listed).targets().items()}

        held = {"Alg.1": "unseen", "Alg.2": "", "Alg.3": "unseen"}
        self.assertEqual(live(self.github("proof", rows=[both]), goal() + third), held)
        # The list, or the marker, says that it did not complete one of the two.
        excused = goal(clauses="; partial: #10") + third
        self.assertEqual(live(self.github("proof", rows=[both]), excused), {**held, "Alg.1": ""})
        partial = {**both, "body": body(partial=True) + body("Alg.3", "3" * 12)}
        self.assertEqual(live(self.github("proof", rows=[partial]), V2 + third), {**held, "Alg.1": ""})
        # An item without a fingerprint, whose state is not computed from records.
        plain = (goal() + third).replace(f"fp: {FP1}; ", "")
        self.assertEqual(live(self.github("proof", rows=[both]), plain), held)
        self.assertEqual(live(self.github("proof", rows=[partial]), plain), {**held, "Alg.1": ""})
        # Another landing's proof was read, and there is none.
        github = self.github(
            rows=[both, {**pull(11, "CLOSED"), "title": both["title"], "body": body("Alg.4", "4" * 12)}]
        )
        github.gh.target_queue_landing = Mock(side_effect=[GitHubError("HTTP 401"), None])
        fourth = f"- [ ] `Alg.4` — fourth (fp: {'4' * 12}; needs: none)\n"
        self.assertEqual(live(github, goal() + third + fourth), {**held, "Alg.4": ""})
        self.assertEqual(github.gh.target_queue_landing.call_count, 2)

    def test_an_items_own_search_corrects_a_landing_whose_proof_cannot_be_read(self):
        native = Forge(url="https://forge.invalid/org/lib")
        full = [pull(500 + n, slug=f"Other.{n}") for n in range(t.MERGED_LIMIT - 1)]
        third = f"- [ ] `Alg.3` — third (fp: {'3' * 12}; needs: none)\n"

        def row(one, three):
            text = body(partial=one) + body("Alg.3", "3" * 12, partial=three)
            return {**pull(state="CLOSED"), "title": "[Merged by Bors] - x", "body": text}

        for listed in (goal(), V2):
            for before, after, why in (
                (row(True, True), row(True, False), "is inflight by marker:10"),
                (row(False, True), row(True, True), None),
                (row(False, True), row(True, False), "is inflight by marker:10"),
            ):
                with self.subTest(v2=listed == V2, why=why):
                    github = self.github("proof", rows=[before, *full], older=[after])
                    view = self.view(native, github, listed=listed + third)
                    self.assertEqual(view.settle(view.items[("Alg", "Alg.3")]), why)
                    self.assertEqual(view.targets().find("Alg.1").status, "open")

    def test_a_confirmed_landing_not_seen_holds_what_it_would_hold_if_it_were(self):
        native = Forge(url="https://forge.invalid/org/lib")
        opened, unseen = ["Alg.1"], []
        earlier = [("confirms", ["10"], R2, OLD)]
        for listed, records, change, note, offered in (
            # A v1 list takes a landing for any text of the section, a v2 list for the current one.
            (goal(), earlier, None, "unseen", unseen),
            (goal(), earlier, "strengthened", "earlier-text", opened),
            (goal(), [*earlier, ("rejects", ["10"], R3)], None, "reopened", opened),
            (V2, earlier, None, "earlier-text", opened),
            (V2, earlier, "editorial", "unseen", unseen),
            # The list says that #10 did not complete the item.
            (goal(clauses="; partial: #10"), [("confirms", ["10"], R3)], None, "", opened),
            # The prompt of a reopened item says that a pull request landed for it.
            (goal(), [("confirms", ["10"], R2), ("incomplete", [], R3)], None, "reopened", opened),
        ):
            with self.subTest(v2=listed == V2, records=records, change=change):
                (self.roadmap / "goals" / "fingerprint-changes" / "x.toml").unlink(missing_ok=True)
                if change:
                    self.classify(change)
                self.assess(*records)
                for sources in ((native, self.github("listing")), (native,)):
                    self.assertEqual(self.states(*sources, listed=listed)[1:], (note, offered))
        # GitHub showed that #10 does not complete the item; what it could not show is another's proof.
        self.assess(("confirms", ["10"], R3))
        other = {**pull(11, "CLOSED", slug="Alg.2", fp=FP2), "title": "[Merged by Bors] - x"}
        github = self.github("proof", rows=[pull(partial=True), other])
        self.assertEqual(self.states(native, github), ("open", "", ["Alg.1"]))

    def test_an_open_pull_request_found_by_an_items_own_search_is_a_landing_no_more(self):
        native = Forge(url="https://forge.invalid/org/lib")
        memory = self.tmp / gs.LANDINGS_FILE
        full = [pull(500 + n, slug=f"Other.{n}") for n in range(t.MERGED_LIMIT)]
        third = f"- [ ] `Alg.3` — third (fp: {'3' * 12}; needs: Alg.1)\n"
        text = body() + body("Alg.2", FP2, partial=True)
        closed = {**pull(state="CLOSED"), "title": "[Merged by Bors] - x", "body": text}
        self.assess(("confirms", ["10"], R3))
        for listed in (goal() + third, V2 + third):
            with self.subTest(v2=V2 in listed):
                memory.unlink(missing_ok=True)
                self.states(native, self.github(rows=[closed], proves=[10]), listed=listed, memory=memory)
                github = self.github(rows=full, older=[{**closed, "state": "OPEN"}], proves=[10])
                view = self.view(native, github, listed=listed, memory=memory)
                live = view.targets()
                self.assertEqual([it.status for it in live.items()], ["done", "open", "open"])
                self.assertEqual(view.settle(live.find("Alg.2")), "is inflight by marker:10")
                self.assertEqual(view.settle(live.find("Alg.3")), "needs Alg.1, which is not done")
                self.assertEqual([it.status for it in view.targets().items()], ["inflight", "inflight", "open"])
                self.assertEqual(json.loads(memory.read_text())["rows"], [])

    def test_an_unreadable_github_neither_forgets_a_landing_nor_counts_as_searched(self):
        memory, now = self.tmp / gs.LANDINGS_FILE, gs.time.time()
        native = Forge(url="https://forge.invalid/org/lib")
        self.states(native, self.github(rows=[pull()]), memory=memory, now=now)
        later = now + 2 * gs.REVALIDATE_S
        view = self.view(native, self.github("listing"), memory=memory, now=later)
        view.settle(view.items[("Alg", "Alg.1")])
        self.assertEqual(view.targets().find("Alg.1").status, "done")
        self.assertEqual(json.loads(memory.read_text())["searched"], {"Alg/Alg.1": {FORGE: later}})
        # The searches of the repositories that can be read still take turns.
        memory.unlink()
        for reads in (["open", "recent", "search Alg.1"], ["open", "recent"]):
            native.reads.clear()
            self.view(native, self.github("listing"), memory=memory, now=now)
            self.assertEqual(native.reads, reads)


class History(unittest.TestCase):
    def test_positions_and_landing_commits_of_the_first_parent_history(self):
        with tempfile.TemporaryDirectory(prefix="goal-history-") as tmp:

            def git(*args):
                env = {
                    **os.environ,
                    **{f"GIT_{w}_{k}": "t@t" for w in ("AUTHOR", "COMMITTER") for k in ("NAME", "EMAIL")},
                }
                return subprocess.run(["git", "-C", tmp, *args], check=True, capture_output=True, text=True, env=env)

            git("init", "--quiet")
            messages = (
                "feat: old (#7)",
                "feat: queue\n\nSource-PR: TauCetiProject/TauCeti#8\nAccepted-Head: x\n\nan explanation",
                "feat: native (#9)\n\nSource-PR: forgejo:https://forge.invalid/Org/Lib@1#9",
                "feat: two (#5)\n\nSource-PR: a/b#5\nSource-PR: a/b#6",
                "Revert it (#7)",
            )
            for message in messages:
                git("commit", "--quiet", "--allow-empty", "-m", message)
            found = gs.history_of(Path(tmp), "HEAD")
            commits = git("rev-list", "--reverse", "HEAD").stdout.split()
            self.assertEqual(found.positions, {sha: n for n, sha in enumerate(commits, 1)})
            self.assertEqual(
                found.landings,
                {(GITHUB, 7): None, (GITHUB, 8): commits[1], (FORGE, 9): commits[2]},
            )
            with self.assertRaisesRegex(aq.AuditQueueError, "cannot be read"):
                gs.history_of(Path(tmp), "absent")


class Round(Fixture):
    """The whole roadmap round of a goal."""

    def setUp(self):
        super().setUp()
        (self.roadmap / "goals" / "G-items.md").write_text(goal())
        store = self.tmp / "claims.git"
        subprocess.run(["git", "init", "--quiet", "--bare", str(store)], check=True)
        self.prompts = []
        self.history = Mock(side_effect=lambda _cfg: gs.History(dict(POSITIONS), dict(self.landed)))
        env = {
            "TAUCETI_GOAL": "G",
            "TAUCETI_GOAL_ONLY": "1",
            "TAUCETI_ROADMAP_TARGETS": "",
            "TAUCETI_RUNTIME_STATUS": str(self.tmp / "status.json"),
            "TAUCETI_RESPECT_CLAIMS": "false",
            "TAUCETI_ROADMAP_SKIP": "",
        }
        self.fetched = Mock(return_value=True)
        for item in (
            patch.dict(os.environ, env),
            patch.object(work, "ensure_fork", return_value="alice/Lib"),
            patch.object(work, "avoid_list", return_value="none"),
            patch.object(work, "fetch_ref", self.fetched),
            patch.object(work, "stage_rubrics", return_value=self.tmp / "rubrics"),
            patch.object(work, "prepare_checkout", return_value=True),
            patch.object(work, "claims_repo", return_value="org/claims"),
            patch.object(cr, "store_for", return_value=cr.Store(str(store), self.tmp / "cache.git", account="me")),
            patch.object(gs, "library_history", self.history),
            patch.object(work, "run_agent_host", side_effect=lambda _cwd, p, *a, **k: self.prompts.append(p) or 0),
        ):
            item.start()
            self.addCleanup(item.stop)
        self.claims = SimpleNamespace(begin_target_work=Mock(return_value=0))
        cfg = SimpleNamespace(state=self.tmp, wid="w", checkout=self.tmp / "checkout", logdir=self.tmp / "logs")
        self.w = SimpleNamespace(cfg=cfg, gh=Forge(), claims=self.claims)

    def author(self):
        opts = SimpleNamespace(agent_name="Claude Code", work_model="claude", source=None)
        work.do_roadmap(self.w, None, SimpleNamespace(reason="auto", pr=0, head=""), opts, bubble=False)
        return self.prompts[-1]

    def test_a_reopened_section_is_assigned_although_a_pull_request_landed_for_it(self):
        self.w.gh = Forge([pull()])
        self.assess(("incomplete", ["10"], R3))
        prompt = self.author()
        self.claims.begin_target_work.assert_called_once_with("Alg", "Alg.1")
        self.assertIn("(`Alg/ASSESSMENTS.md`, under the section's id) found that what landed does not", prompt)
        self.assertIn("needs: none; assessed: what landed does not complete it)", prompt)
        self.assertEqual(self.history.call_count, 1)

    def test_the_assignment_says_what_the_items_own_search_found(self):
        self.classify("strengthened")
        self.w.gh = Forge(older=[pull(fp=OLD)])
        prompt = self.author()
        self.assertIn("needs: none; landed for an earlier text of the section)", prompt)
        self.assertIn("landed for `Alg.1` as an earlier text of the roadmap stated it", prompt)

    def test_an_item_is_passed_over_when_its_own_search_reopens_what_it_needs(self):
        def both(partial):
            return {**pull(), "body": body(partial=partial) + body("Alg.2", FP2, partial=True)}

        self.assess(("confirms", ["10"], R3))
        third = f"- [ ] `Alg.3` — third (fp: {'3' * 12}; needs: Alg.1)\n"
        fourth = f"- [ ] `Alg.4` — fourth (fp: {'4' * 12}; needs: none)\n"
        for listed in (goal(), V2):
            # The listing is from before #10's marker for Alg.1 was corrected, Alg.2's search from after.
            for items, forge, taken in (
                (listed + third + fourth, Forge([both(False)], older=[both(True)]), "Alg.4"),
                (listed + third, Forge([both(False)], older=[both(True)]), None),
                (listed + third, Forge([both(True)]), "Alg.1"),
                (listed + third, Forge([both(False)]), "Alg.2"),
            ):
                with self.subTest(v2=listed == V2, taken=taken):
                    (self.roadmap / "goals" / "G-items.md").write_text(items)
                    self.w.gh = forge
                    self.claims.begin_target_work.reset_mock()
                    if taken is None:
                        with self.assertRaisesRegex(TargetsPassedOver, "none of the 2 .* needs an item no longer done"):
                            self.author()
                        self.claims.begin_target_work.assert_not_called()
                    else:
                        self.author()
                        self.claims.begin_target_work.assert_called_once_with("Alg", taken)
                    rows = json.loads((self.tmp / gs.LANDINGS_FILE).read_text())["rows"]
                    self.assertEqual(len(rows), 1 if taken == "Alg.2" else 0)

    def break_chain(self):
        """Make the credit chain of Alg.1 one that cannot be read: a confirmation of no credit of it."""
        store, pair = cr.store_for(self.tmp), cr.Pair("Alg", "Alg.1", 1, FP1)
        evidence = {"declarations": [{"name": "Lib.thm", "in": "TauCeti"}], "coverage": "Lib.thm is the section."}
        credit = cr.credit_record(pair, repository="org/lib", revision=R2, evidence=evidence, author="alice")
        store.append(pair, cr.record_credit(store, pair, credit), cr.confirmation_record("f" * 40, "bob"))

    def test_a_chain_found_to_hold_the_list_by_an_items_own_search_starts_no_ordinary_round(self):
        def both(partial):
            return {**pull(), "body": body(partial=partial) + body("Alg.2", FP2, partial=True)}

        def edited():  # the listing is from before #10's marker for Alg.1 was corrected
            return Forge([both(False)], older=[both(True)])

        def opened():  # an open pull request for Alg.4 that only its own search reaches
            return Forge([both(True)], late=[pull(30, "OPEN", slug="Alg.4", fp="4" * 12)])

        self.assess(("confirms", ["10"], R3))
        fourth = f"- [ ] `Alg.4` — fourth (fp: {'4' * 12}; needs: none)\n"
        path = self.tmp / "targets.md"
        env = {"TAUCETI_GOAL": "", "TAUCETI_ROADMAP_TARGETS": str(path), "TAUCETI_ROADMAP_TARGETS_FALLBACK": "1"}
        chain = r"Alg/Alg\.1: record [0-9a-f]{12}: names no credit"
        ordinary, stopped = "an ordinary round", "no round"
        for broken in (False, True):
            if broken:
                self.break_chain()
            for listed in (goal(), V2):
                for items, forge, held, readable, unreadable in (
                    (listed, edited(), None, ([], ordinary), ([], stopped)),
                    # Unrelated work goes on, and the list is not out of it while another worker has the item.
                    (listed + fourth, edited(), None, (["Alg.4"], "Alg.4"), (["Alg.4"], "Alg.4")),
                    (listed + fourth, edited(), "Alg.4", (["Alg.4"], ordinary), (["Alg.4"], ordinary)),
                    (listed + fourth, opened(), None, (["Alg.1"], "Alg.1"), ([], stopped)),
                ):
                    claims, end = unreadable if broken else readable
                    with self.subTest(broken=broken, v2=listed == V2, claims=claims, end=end):
                        path.write_text(items)
                        (self.tmp / gs.LANDINGS_FILE).unlink(missing_ok=True)
                        self.w.gh = forge
                        self.claims.begin_target_work.reset_mock()
                        self.claims.begin_target_work.side_effect = lambda _area, slug, held=held: int(slug == held)
                        self.prompts.clear()
                        with patch.dict(os.environ, env), patch.object(work, "random_roadmap_area", return_value="Alg"):
                            if end == stopped:
                                with self.assertRaisesRegex(NoProgress, chain) as ended:
                                    self.author()
                                self.assertIs(type(ended.exception), NoProgress)
                            else:
                                self.author()
                        assigned = [re.findall(r"Your target is assigned: `([^`]+)`", p) for p in self.prompts]
                        self.assertEqual(assigned, {ordinary: [[]], stopped: []}.get(end, [[end]]))
                        self.assertEqual([c.args[1] for c in self.claims.begin_target_work.call_args_list], claims)

    def test_a_forgejo_only_worker_authors_without_github(self):
        self.w.gh = Forge([pull()], url="https://forge.invalid/org/lib")
        self.w.gh.direct_source = True
        gh = SimpleNamespace(repo="TauCetiProject/TauCeti", target_marker_prs=Mock(side_effect=GitHubError("401")))
        with (
            patch.dict(os.environ, {"TAUCETI_ROADMAP_TARGETS_GITHUB": "1"}),
            patch.object(work, "GitHubMarkerReads", side_effect=lambda: t.GitHubMarkerReads(gh)),
        ):
            self.author()
            self.claims.begin_target_work.assert_called_once_with("Alg", "Alg.2")
            # The records say Alg.1 landed on GitHub, which cannot be asked.
            (self.tmp / gs.LANDINGS_FILE).unlink()
            self.w.gh.recent = []
            self.assess(("confirms", ["10"], R3))
            with self.assertRaises(NoEligibleTarget):
                self.author()
        gh.target_marker_prs.assert_called()

    def test_the_librarys_history_is_not_read_without_an_assessment_to_place(self):
        self.assess(("not-assessed", [], R3))
        self.author()
        self.history.assert_not_called()

    def test_unreadable_records_start_no_agent_and_are_not_nothing_eligible(self):
        assessments = self.roadmap / "TauCetiRoadmap" / "Alg" / "ASSESSMENTS.md"

        def broken_history():
            self.assess(("confirms", ["10"], R3))
            self.history.side_effect = aq.AuditQueueError("history cannot be fetched")

        for write, why in (
            (lambda: assessments.write_text("<!--tauceti-assessment:v1 {}-->\n"), "Alg/ASSESSMENTS.md: an assess"),
            (lambda: assessments.write_text('<!--tauceti-assessment:v1 {"id":\n"x"}-->\n'), "is not one line of JSON"),
            (lambda: self.assess(("maybe", ["10"], R3)), "Alg.1: the records about it are not consistent"),
            (broken_history, "history cannot be fetched"),
        ):
            with self.subTest(why=why), patch.dict(os.environ, {"TAUCETI_GOAL_ONLY": "0"}):
                write()
                with self.assertRaisesRegex(NoProgress, why) as ended:
                    self.author()
                self.assertNotIsInstance(ended.exception, NoEligibleTarget)
        self.claims.begin_target_work.assert_not_called()
        self.assertEqual(self.prompts, [])

    def test_a_private_list_with_fingerprints_reads_the_checkout_its_agent_is_given(self):
        listed = self.tmp / "targets.md"
        listed.write_text(goal())
        self.w.gh = Forge([pull()])
        self.assess(("confirms", ["10"], R3))
        with patch.dict(os.environ, {"TAUCETI_GOAL": "", "TAUCETI_ROADMAP_TARGETS": str(listed)}):
            self.author()
        self.claims.begin_target_work.assert_called_once_with("Alg", "Alg.2")
        self.assertEqual([c.args[0] for c in self.fetched.call_args_list].count(work.ROADMAP), 1)


if __name__ == "__main__":
    unittest.main()
