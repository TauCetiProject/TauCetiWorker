#!/usr/bin/env python3
"""The audit queue over synthetic roadmap checkouts, a local claims repository and local files. No
forge is contacted; tauceti_tools.section_state must be importable."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import argparse
import contextlib
import gzip
import io
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from tauceti_worker import audit_queue as aq  # noqa: E402
from tauceti_worker import audits_cli  # noqa: E402
from tauceti_worker import credits as cr  # noqa: E402
from tauceti_worker.config import Die, audits_per_day  # noqa: E402
from tauceti_worker.constants import TAUCETI  # noqa: E402
from tauceti_worker.targets import parse_targets, target_markers  # noqa: E402

try:
    from tauceti_tools import section_state  # noqa: F401
    from tauceti_tools.section_state import carried_texts  # noqa: F401
except ImportError:
    section_state = None
NEEDS_STATE = unittest.skipIf(section_state is None, "tauceti_tools.section_state is not importable")

FP, OLD, OTHER = "aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc"
R1, R2, R3, R4 = ("1" * 40, "2" * 40, "3" * 40, "4" * 40)
POSITIONS = {R1: 1, R2: 2, R3: 3, R4: 4}
GOAL = f"""<!-- tauceti-targets:v1 -->
<!-- fingerprint-rule: 1 -->
# Goal

## Alg
- [ ] `Alg.1.1` — first (fp: {FP}; needs: none)
- [ ] `Alg.1.2` — second (fp: {FP}; needs: none)
- [ ] `Alg.1.3` — third (fp: {FP}; needs: none)
- [ ] `Alg.1.4` — no fingerprint (needs: none)
"""


def body(key, fp=FP, rule=1, partial=False, **more):
    data = {"focus": "Alg", "id": key}
    if partial:
        data["partial"] = True
    if fp is not None:
        data.update(fp=fp, fp_rule=rule, **more)
    return f"Work.\n\n<!--tauceti-target:v1 {json.dumps(data, separators=(',', ':'))}-->\n"


def pull(number, key, *, revision=R2, merged_at=1000, state="MERGED", verified=True, **marker):
    return {
        "number": number,
        "state": state,
        "baseRefName": "main",
        "body": body(key, **marker),
        "verified": verified,
        "revision": revision,
        "merged_at": merged_at,
    }


def assessment(ident, key, verdict, evidence, revision=R3, fp=FP, at="2026-12-01T00:00:00Z", **extra):
    record = {
        "id": ident.ljust(64, "0"),
        "section": {"focus": "Alg", "id": key},
        "fp": fp,
        "fp_rule": 1,
        "roadmap_commit": R1,
        "revision": revision,
        "mathlib": R1,
        "verdict": verdict,
        "evidence": [{"kind": k, "ref": r} for k, r in evidence],
        "independent": True,
        "declarations": [],
        "auditor": "auditor-a",
        "at": at,
    }
    record.update(extra)
    return record


def assessments_file(records):
    text = '<!--tauceti-assessments:v1 {"roadmap":"Alg"}-->\n# Section assessments: Alg\n'
    for r in records:
        text += (
            f"\n<!--tauceti-assessment:v1 {json.dumps(r, sort_keys=True, separators=(',', ':'))}-->\n## x\n\nreason\n"
        )
    return text


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="audit-queue-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.roadmap = self.tmp / "roadmap"
        (self.roadmap / "goals").mkdir(parents=True)
        (self.roadmap / "TauCetiRoadmap" / "Alg").mkdir(parents=True)
        (self.roadmap / "goals" / "G-items.md").write_text(GOAL)

    def chosen(self):
        chosen, skipped = aq.sections([parse_targets(GOAL)], self.roadmap)
        self.assertEqual(skipped, ["Alg.1.4"])
        return chosen

    def write_assessments(self, records):
        (self.roadmap / "TauCetiRoadmap" / "Alg" / "ASSESSMENTS.md").write_text(assessments_file(records))

    def queue(self, landings=(), records=(), **inputs):
        self.write_assessments(records)
        inputs.setdefault("revisions", dict(POSITIONS))
        inputs.setdefault("base", "main")
        data = aq.Inputs(now=5000, assessments=aq.read_assessments(self.roadmap), landings=list(landings), **inputs)
        return aq.entries(self.chosen(), data)


@NEEDS_STATE
class Queue(Fixture):
    def test_an_unreviewed_landing_is_due_until_an_assessment_covers_its_material(self):
        landing = [pull(10, "Alg.1.1")]
        (entry,) = self.queue(landing)
        self.assertEqual(
            entry,
            {
                "key": "Alg.1.1",
                "fp": FP,
                "fp_rule": 1,
                "reason": "unreviewed-marker",
                "evidence": [{"kind": "marker", "ref": "10"}],
            },
        )
        covered = assessment("a1", "Alg.1.1", "confirms", [("marker", "10")], revision=R3)
        self.assertEqual(self.queue(landing, [covered]), [])
        # An assessment at a revision before the landing does not cover it.
        early = assessment("a2", "Alg.1.1", "confirms", [("marker", "10")], revision=R1)
        (entry,) = self.queue(landing, [early])
        self.assertEqual(entry["reason"], "unreviewed-marker")
        self.assertEqual(entry["last_assessed"], {"revision": R1, "id": "a2".ljust(64, "0")})

    def test_an_entry_cites_at_most_one_records_evidence(self):
        rows = [pull(n, "Alg.1.1", merged_at=n) for n in range(100, 125)]
        (entry,) = self.queue(rows)
        self.assertEqual([e["ref"] for e in entry["evidence"]], [str(n) for n in range(100, 120)])

    def test_partial_open_and_unverified_landings_are_not_due(self):
        rows = [
            pull(10, "Alg.1.1", partial=True),
            pull(11, "Alg.1.2", state="OPEN", verified=False),
            pull(12, "Alg.1.3", state="CLOSED", verified=False),
        ]
        self.assertEqual(self.queue(rows), [])

    def test_a_partial_clause_names_a_content_pull_request_whether_or_not_its_row_has_a_url(self):
        own, other = f"https://github.com/{TAUCETI}/pull/42", "https://github.com/else/lib/pull/42"
        forgejo = "https://forge.invalid/org/lib/pull/42"
        confirms = assessment("a1", "Alg.1.1", "confirms", [("marker", "42")])
        self.write_assessments([confirms])

        def status(clause, url=None):
            goal = GOAL.replace(f"first (fp: {FP}; needs: none)", f"first (fp: {FP}; needs: none; partial: {clause})")
            section = next(s for s in aq.sections([parse_targets(goal)], self.roadmap)[0] if s.key == "Alg.1.1")
            row = pull(42, "Alg.1.1")
            if url is not None:
                row["url"] = url
            inputs = aq.Inputs(
                now=5000,
                assessments=aq.read_assessments(self.roadmap),
                landings=[row],
                revisions=POSITIONS,
                base="main",
            )
            return section_state.effective(section.spec(), aq.gather(section, inputs).records).status

        self.assertEqual(status("#7"), "done")
        cases = (
            ("#42", None, "open"),
            ("#42", own, "open"),  # the same pull request once a targeted read adds its URL
            (own.upper(), own, "open"),
            (own, None, "open"),  # the URL of a row GitHub's listing gives without one
            (other, own, "done"),
            (forgejo, own, "done"),
            # A row of another repository is no marker evidence, so nothing confirms the section.
            ("#7", forgejo, "open"),
            ("#7", other, "open"),
        )
        for clause, url, want in cases:
            self.assertEqual(status(clause, url), want, (clause, url))

    def test_same_numbered_landings_on_two_forges_give_only_the_github_one_as_evidence(self):
        native = {**pull(42, "Alg.1.1", merged_at=1000), "source": "forge.invalid/org/lib"}
        github = pull(42, "Alg.1.1", merged_at=3000)
        later = pull(43, "Alg.1.2", merged_at=2000)
        rows = [native, github, later]
        self.write_assessments([])
        section = next(s for s in self.chosen() if s.key == "Alg.1.1")
        inputs = aq.Inputs(now=5000, landings=rows, revisions=dict(POSITIONS), base="main")
        got = aq.gather(section, inputs)
        self.assertEqual([m["ref"] for m in got.records["markers"]], ["42"])
        self.assertEqual(got.times, {"marker:42": 3000})
        state = section_state.effective(section.spec(), got.records)
        self.assertEqual((state.reason, list(state.due_evidence)), ("unreviewed-marker", ["marker:42"]))
        # Aged by the GitHub landing alone, Alg.1.1 waits behind the older Alg.1.2.
        due = self.queue(rows)
        self.assertEqual([e["key"] for e in due], ["Alg.1.2", "Alg.1.1"])
        self.assertEqual(due[1]["evidence"], [{"kind": "marker", "ref": "42"}])
        self.assertEqual(aq.left_out(self.chosen(), rows), 1)

    def test_a_landing_on_another_forge_is_no_evidence_whatever_github_pull_request_has_its_number(self):
        native = {**pull(42, "Alg.1.1"), "url": "https://forge.invalid/org/lib/pulls/42"}
        github = pull(42, "Alg.1.2")
        confirms = assessment("a1", "Alg.1.1", "confirms", [("marker", "42")])
        self.write_assessments([confirms])
        section = next(s for s in self.chosen() if s.key == "Alg.1.1")

        def state(rows):
            inputs = aq.Inputs(
                now=5000,
                assessments=aq.read_assessments(self.roadmap),
                landings=rows,
                revisions=dict(POSITIONS),
                base="main",
            )
            got = aq.gather(section, inputs)
            found = section_state.effective(section.spec(), got.records)
            return got.records["markers"], (found.status, found.reason, list(found.due_evidence))

        self.assertEqual(state([native, github]), state([]))
        self.assertEqual(state([native, github])[0], [])
        due = self.queue([native, github], [confirms])
        self.assertEqual([(e["key"], e["evidence"]) for e in due], [("Alg.1.2", [{"kind": "marker", "ref": "42"}])])

    def test_order_is_reason_then_oldest_evidence_then_key(self):
        rows = [
            pull(10, "Alg.1.1", merged_at=3000),
            pull(11, "Alg.1.2", merged_at=1000),
            pull(12, "Alg.1.3", fp=None),
        ]
        due = self.queue(rows)
        self.assertEqual(
            [(e["key"], e["reason"]) for e in due],
            [("Alg.1.2", "unreviewed-marker"), ("Alg.1.1", "unreviewed-marker"), ("Alg.1.3", "unknown-basis-marker")],
        )
        self.assertEqual(aq.queue_file(due, 1), {"schema": aq.SCHEMA, "entries": due[:1]})

    def test_an_editorial_change_carries_a_reviewed_landing_and_a_strengthened_one_does_not(self):
        row = pull(10, "Alg.1.1", fp=OLD)
        row["reviewer"] = "reader"
        (entry,) = self.queue([row])
        self.assertEqual(entry["reason"], "spec-changed")
        change = {"id": "c#section1", "key": "Alg.1.1", "kind": "editorial", "from_fp": OLD, "to_fp": FP, "fp_rule": 1}
        self.assertEqual(self.queue([row], classifications=[change]), [])
        self.assertEqual(
            self.queue([row], classifications=[dict(change, kind="strengthened")])[0]["reason"], "spec-changed"
        )

    def test_conflicting_assessments_carry_every_piece_either_names(self):
        rows = [pull(10, "Alg.1.1"), pull(11, "Alg.1.1"), pull(12, "Alg.1.1")]
        for row in rows:
            row["reviewer"] = "reader"
        confirms = assessment("a1", "Alg.1.1", "confirms", [("marker", "10"), ("marker", "11")])
        rejects = assessment(
            "a2", "Alg.1.1", "rejects", [("marker", "10"), ("marker", "13")], at="2026-12-02T00:00:00Z"
        )
        (entry,) = self.queue(rows, [confirms, rejects])
        self.assertEqual(entry["reason"], "conflicting-assessments")
        refs = [e["ref"] for e in entry["evidence"]]
        # The union of what the disputing pair names, and nothing else: 12 is not disputed.
        self.assertEqual(sorted(refs), ["10", "11", "13"])
        # An assessment naming all of them, later than both, settles the dispute.
        settle = assessment(
            "a3",
            "Alg.1.1",
            "confirms",
            [("marker", r) for r in ("10", "11", "12", "13")],
            revision=R4,
            at="2026-12-03T00:00:00Z",
        )
        self.assertNotIn(
            "conflicting-assessments", [e["reason"] for e in self.queue(rows, [confirms, rejects, settle])]
        )

    def test_a_mixed_reaudit_settles_the_conflict_that_queued_it(self):
        r5 = "5" * 40
        revisions = {**POSITIONS, r5: 5}
        rows = [pull(10, "Alg.1.1", revision=R1), pull(11, "Alg.1.1", revision=R1)]
        both = assessment("a1", "Alg.1.1", "confirms", [("marker", "10"), ("marker", "11")], revision=R2)
        rejects = assessment("a2", "Alg.1.1", "rejects", [("marker", "10")], at="2026-12-02T00:00:00Z")
        (entry,) = self.queue(rows, [both, rejects], revisions=revisions)
        self.assertEqual(entry["reason"], "conflicting-assessments")
        self.assertEqual(entry["evidence"], [{"kind": "marker", "ref": "10"}, {"kind": "marker", "ref": "11"}])

        def mixed(n, revision, at):
            # What `audit apply` writes for a confirms answer that judged some evidence insufficient:
            # one record per verdict, alike but for id, verdict and evidence.
            shared = {"revision": revision, "at": at, "reason": "11 completes the section; 10 does not"}
            return [
                assessment(f"c{n}", "Alg.1.1", "confirms", [("marker", "11")], **shared),
                assessment(f"r{n}", "Alg.1.1", "rejects", [("marker", "10")], **shared),
            ]

        settled = [both, rejects, *mixed(4, R4, "2026-12-03T00:00:00Z")]
        self.assertEqual(self.queue(rows, settled, revisions=revisions), [])
        again = [*settled, *mixed(5, r5, "2026-12-04T00:00:00Z")]
        self.assertEqual(self.queue(rows, again, revisions=revisions), [])

    def test_classifications_are_read_and_roadmap_entries_reported(self):
        directory = self.roadmap / "goals" / "fingerprint-changes"
        directory.mkdir()
        (directory / "Alg-1.toml").write_text(
            f'[[section]]\nkey = "Alg.1.1"\nfrom_fp = "{OLD}"\nto_fp = "{FP}"\nfp_rule = 1\nkind = "editorial"\n\n'
            f'[[roadmap]]\nroadmap = "Alg"\nkind = "editorial"\nfp_rule = 1\nsections = 2\ndigest = "{"c" * 64}"\n'
        )
        rows, bulk = aq.read_classifications(self.roadmap)
        self.assertEqual(
            rows,
            [
                {
                    "id": "goals/fingerprint-changes/Alg-1.toml#section1",
                    "key": "Alg.1.1",
                    "kind": "editorial",
                    "from_fp": OLD,
                    "to_fp": FP,
                    "fp_rule": 1,
                }
            ],
        )
        self.assertEqual(bulk, ["goals/fingerprint-changes/Alg-1.toml#roadmap1"])


CONVERSION = (
    f'[[conversion]]\nkey = "Alg.1.1"\nfrom_rule = 1\nfrom_fp = "{OLD}"\nto_rule = 2\nto_fp = "{FP}"\n'
    f'context = "o1/l1"\nroadmap_commit = "{R1}"\n'
)


@NEEDS_STATE
class Rules(Fixture):
    """A list under fingerprint rule 2, with a context digest, and records of both rules."""

    GOAL = GOAL.replace("fingerprint-rule: 1", "fingerprint-rule: 2").replace("(fp: ", "(ctx: o2/l1; fp: ")

    def convert(self, text=CONVERSION):
        directory = self.roadmap / "goals" / "fingerprint-changes"
        directory.mkdir(exist_ok=True)
        (directory / "rule-2.toml").write_text(text)

    def converter(self, lines, whole):
        """What TauCetiRoadmap's `convert_fingerprints.py --write` does with `lines` where the text of
        Alg.1.1 at R1 has the rule 1 fingerprint `whole`: it checks every digit given against the text's
        and writes 12 of them. Returns the lines it refuses."""
        refused, entries = [], []
        for line in lines:
            m = re.fullmatch(r"(\S+)\s+([0-9a-f]{12,64})\s+([0-9a-f]{40})", line)
            if m and m[1] == "Alg.1.1" and whole.startswith(m[2]) and m[3] == R1:
                entries.append(CONVERSION.replace(OLD, m[2][:12]).replace("o1/l1", "o2/l1"))
            else:
                refused.append(line)
        self.convert("\n".join(entries))
        return refused

    def inputs(self, landings=(), records=(), ledger=None):
        self.write_assessments(records)
        rows, _ = aq.read_classifications(self.roadmap)
        return aq.Inputs(
            now=5000,
            assessments=aq.read_assessments(self.roadmap),
            classifications=rows,
            landings=list(landings),
            ledger=ledger or {},
            revisions=dict(POSITIONS),
            base="main",
        )

    def due(self, landings=(), records=(), ledger=None):
        data, unread = self.inputs(landings, records, ledger), []
        chosen, _ = aq.sections([parse_targets(self.GOAL)], self.roadmap)
        return [(e["key"], e["reason"]) for e in aq.entries(chosen, data, unread)], unread

    def test_the_context_clause_is_no_part_of_the_item_shown_or_remembered(self):
        item = parse_targets(self.GOAL).find("Alg.1.1")
        self.assertEqual((item.context, item.fp, item.fp_rule), ("o2/l1", FP, 2))
        self.assertEqual(item.meta, (f"fp: {FP}",))
        self.assertIn('"ctx":"o2/l1"', target_markers(item, R1)[0])
        self.assertNotIn('"ctx"', target_markers(parse_targets(GOAL).find("Alg.1.1"), R1)[0])

    def test_a_record_of_rule_1_is_named_until_it_is_converted(self):
        landed = [pull(7, "Alg.1.1", fp=OLD)]
        self.assertEqual(self.due(landed), ([("Alg.1.1", "unconverted-record")], [f"Alg.1.1 {OLD} -"]))
        self.convert()
        self.assertEqual(self.due(landed), ([("Alg.1.1", "unreviewed-marker")], []))
        confirmed = assessment("a1", "Alg.1.1", "confirms", [("marker", "7")], fp=FP, fp_rule=2, context="o2/l1")
        self.assertEqual(self.due(landed, [confirmed]), ([], []))

    def test_only_unconverted_records_are_named_and_whatever_reason_comes_first(self):
        self.convert()
        converted = [pull(7, "Alg.1.1", fp=OLD)]
        read = assessment("a1", "Alg.1.1", "confirms", [("marker", "7")], fp=OLD)
        self.assertEqual(self.due(converted, [read])[1], [])
        landed = [*converted, pull(42, "Alg.1.1", fp=OTHER, roadmap_sha=R1)]
        named = [f"Alg.1.1 {OTHER} {R1}"]
        self.assertEqual(self.due(landed, [read]), ([("Alg.1.1", "unconverted-record")], named))
        unreviewed = [*landed, pull(50, "Alg.1.1", rule=2)]
        self.assertEqual(self.due(unreviewed, [read]), ([("Alg.1.1", "unreviewed-marker")], named))
        disputed = assessment("a2", "Alg.1.1", "rejects", [("marker", "7")], fp_rule=2)
        self.assertEqual(self.due(landed, [read, disputed]), ([("Alg.1.1", "conflicting-assessments")], named))

    def test_a_record_is_not_named_once_assessments_of_the_current_text_answer_it(self):
        third, fourth = "d" * 12, "e" * 12
        landed = [pull(42, "Alg.1.1", fp=OTHER), pull(43, "Alg.1.1", fp=third)]
        both = assessment("a1", "Alg.1.1", "confirms", [("marker", "42"), ("marker", "43")], fp=fourth)
        lines = [f"Alg.1.1 {OTHER} -", f"Alg.1.1 {third} -", f"Alg.1.1 {fourth} {R1}"]
        self.assertEqual(self.due(landed, [both])[1], lines)
        rejects = assessment("a2", "Alg.1.1", "rejects", [("marker", "42")], revision=R4, fp_rule=2)
        self.assertEqual(self.due(landed, [both, rejects])[1], lines[1:])
        # Two verdicts answer the old one together.
        confirms = assessment("a3", "Alg.1.1", "confirms", [("marker", "43")], revision=R4, fp_rule=2)
        self.assertEqual(self.due(landed, [both, rejects, confirms]), ([], []))

    def test_a_conversion_checks_every_digit_a_record_gives(self):
        whole = OLD + "1" * 52
        evidence = {"declarations": [{"name": "Lib.thm", "in": "TauCeti"}], "coverage": "Lib.thm is the section."}

        def credit(fp):
            pair = cr.Pair.checked("Alg", "Alg.1.1", 1, fp)
            data = cr.credit_record(
                pair, repository="org/lib", revision=R2, evidence=evidence, author="writer", roadmap_sha=R1, now=1000
            )
            confirmed = cr.confirmation_record("a" * 40, "reader", now=1100)
            return {"ledger": {pair: cr.Chain("b" * 40, (cr.Record("a" * 40, data), cr.Record("b" * 40, confirmed)))}}

        def marker(fp):
            return {"landings": [{**pull(7, "Alg.1.1", fp=fp, roadmap_sha=R1), "reviewer": "reader"}]}

        def judged(fp):
            confirms = assessment("a1", "Alg.1.1", "confirms", [("marker", "7")], fp=fp)
            return {"landings": [pull(7, "Alg.1.1", rule=2, ctx="o2/l1")], "records": [confirms]}

        def status(given):
            section = next(s for s in aq.sections([parse_targets(self.GOAL)], self.roadmap)[0] if s.key == "Alg.1.1")
            return aq.state_of(section, self.inputs(**given))[0].status

        for record in (credit, marker, judged):
            for fp in (OLD + "0" * 52, whole[:-1] + "0", OLD, whole[:13], whole):
                with self.subTest(record=record.__name__, fp=fp):
                    self.convert("")
                    given, line = record(fp), f"Alg.1.1 {fp} {R1}"
                    before = status(given)
                    self.assertNotEqual(before, "done")
                    self.assertEqual(self.due(**given)[1], [line])
                    right = whole.startswith(fp)
                    self.assertEqual(self.converter([line], whole), [] if right else [line])
                    self.assertEqual(status(given), "done" if right else before)
                    self.assertEqual(self.due(**given)[1], [] if right else [line])

    def test_records_alike_in_the_shown_digits_alone_are_each_named(self):
        fps = [OLD, OLD + "0" * 52, OLD + "1" * 52]
        landed = [pull(n, "Alg.1.1", fp=fp, roadmap_sha=R1) for n, fp in enumerate((*fps, OLD), 7)]
        self.assertEqual(self.due(landed)[1], [f"Alg.1.1 {fp} {R1}" for fp in fps])

    def test_an_assessment_without_12_to_64_digits_of_a_fingerprint_is_refused(self):
        for fp in ("b" * 11, OLD + "0" * 53, OLD + "x", f"{OLD} {R1}\n"):
            with self.subTest(fp=fp), self.assertRaisesRegex(aq.AuditQueueError, "fingerprint"):
                self.due(records=[assessment("a1", "Alg.1.1", "confirms", [("marker", "7")], fp=fp)])

    def test_credits_and_unreadable_chains_of_rule_1_are_named(self):
        pair = cr.Pair("Alg", "Alg.1.1", 1, OTHER + "0" * 52)
        evidence = {"declarations": [{"name": "Lib.thm", "in": "TauCeti"}], "coverage": "Lib.thm is the section."}
        data = cr.credit_record(
            pair, repository="org/lib", revision=R2, evidence=evidence, author="writer", roadmap_sha=R1, now=1000
        )
        credit, broken = cr.Record("a" * 40, data), cr.Record("b" * 40, {"unreadable": "not JSON"})
        landed, named = [pull(50, "Alg.1.1", rule=2)], [f"Alg.1.1 {pair.fp} {R1}"]
        for records in ((credit,), (credit, broken)):
            ledger = {pair: cr.Chain(records[-1].oid, records)}
            self.assertEqual(self.due(ledger=ledger), ([("Alg.1.1", "unconverted-record")], named))
            self.assertEqual(self.due(landed, ledger=ledger), ([("Alg.1.1", "unreviewed-marker")], named))
        judged = assessment("a1", "Alg.1.1", "confirms", [("credit", credit.oid)], fp_rule=2, context="o2/l1")
        self.assertEqual(self.due((), [judged], {pair: cr.Chain(credit.oid, (credit,))}), ([], []))

    def chain(self, rule, fp, *credits, broken=False):
        """A credit chain of Alg.1.1: (created, expires, its confirmation or withdrawal and when) each."""
        evidence = {"declarations": [{"name": "Lib.thm", "in": "TauCeti"}], "coverage": "Lib.thm is the section."}
        pair, records = cr.Pair("Alg", "Alg.1.1", rule, fp), []
        for created, expires, *decided in credits:
            data = cr.credit_record(
                pair,
                repository="org/lib",
                revision=R2,
                evidence=evidence,
                author="writer",
                now=created,
                lifetime=expires - created,
            )
            records.append(cr.Record(f"{rule}{len(records)}".ljust(40, "a"), data))
            for kind, at in decided:
                of = records[-1].oid
                data = (
                    cr.confirmation_record(of, "reader", now=at)
                    if kind == "confirmed"
                    else cr.withdrawal_record(of, "reader", "weaker", now=at)
                )
                records.append(cr.Record(f"{rule}{len(records)}".ljust(40, "a"), data))
        if broken:
            records.append(cr.Record(f"{rule}f".ljust(40, "a"), {"unreadable": "not JSON"}))
        return {pair: cr.Chain(records[-1].oid, tuple(records))}

    def test_the_credits_of_one_text_hold_its_section_as_the_state_function_says(self):
        self.convert()
        section = next(s for s in aq.sections([parse_targets(self.GOAL)], self.roadmap)[0] if s.key == "Alg.1.1")
        histories = (
            [(1000, 9000)],
            [(1000, 4000)],
            [(1000, 9000, ("withdrawn", 2000))],
            [(1000, 4000, ("withdrawn", 2000))],
            [(1000, 4000, ("withdrawn", 4500))],
            [(1000, 9000, ("confirmed", 2000))],
            [(1000, 4000), (4500, 9000)],
            [(1000, 4000, ("withdrawn", 2000)), (4500, 9000, ("withdrawn", 4600))],
        )
        seen = set()
        for earlier, now in itertools.product(histories, histories):
            with self.subTest(earlier=earlier, now=now):
                inputs = self.inputs(ledger=self.chain(1, OLD, *earlier) | self.chain(2, FP, *now))
                found = {state.state for state in aq.credit_states(section, inputs).values()}
                want = "done" if "confirmed" in found else "provisional" if "live" in found else "open"
                self.assertEqual(aq.state_of(section, inputs)[0].status, want)
                seen.add(want)
        self.assertEqual(seen, {"done", "provisional", "open"})
        self.convert("")
        self.assertEqual([p.fp_rule for p in aq.credit_states(section, self.inputs(ledger=inputs.ledger))], [2])

    def test_a_converted_credit_is_evidence_where_an_unreadable_chain_holds_its_section(self):
        ledger = self.chain(1, OLD, (1000, 9000)) | self.chain(2, FP, (1000, 9000), broken=True)
        chosen, _ = aq.sections([parse_targets(self.GOAL)], self.roadmap)
        for change, cited in (("", []), (CONVERSION, [{"kind": "credit", "ref": "10".ljust(40, "a")}])):
            self.convert(change)
            (entry,) = aq.entries(chosen, self.inputs(ledger=ledger))
            self.assertEqual((entry["reason"], entry["evidence"]), ("malformed-chain", cited))

    def test_an_assessment_under_the_earlier_rule_is_of_the_current_text_once_converted(self):
        landed = [pull(7, "Alg.1.1", rule=2)]
        record = assessment("a1", "Alg.1.1", "not-assessed", [("marker", "7")], fp=OLD)
        chosen, _ = aq.sections([parse_targets(self.GOAL)], self.roadmap)
        last = {"revision": R3, "id": record["id"]}
        editorial = (
            f'[[section]]\nkey = "Alg.1.1"\nfrom_fp = "{OTHER}"\nto_fp = "{OLD}"\nfp_rule = 1\nkind = "editorial"\n'
        )
        for change, fp, found in (
            ("", OLD, None),
            (CONVERSION, OLD, last),
            # An editorial change gives another text, which a conversion of the later one does not join.
            (CONVERSION + editorial, OTHER, None),
        ):
            self.convert(change)
            (entry,) = aq.entries(chosen, self.inputs(landed, [{**record, "fp": fp}]))
            self.assertEqual((entry["reason"], entry.get("last_assessed")), ("unreviewed-marker", found))

    def test_a_marker_naming_no_roadmap_commit_is_named_without_one(self):
        for sha, shown in ((R1, R1), ([], "-"), (7, "-"), (None, "-"), ("main", "-"), (R1 + "\n", "-")):
            with self.subTest(sha=sha):
                landed = [pull(7, "Alg.1.1", fp=OLD, roadmap_sha=sha)]
                self.assertEqual(self.due(landed)[1], [f"Alg.1.1 {OLD} {shown}"])

    def test_a_changed_context_comes_after_every_other_reason(self):
        landed = [pull(7, "Alg.1.1", rule=2, merged_at=1), pull(8, "Alg.1.2", rule=2)]
        confirmed = assessment("a1", "Alg.1.1", "confirms", [("marker", "7")], fp_rule=2, context="o1/l1")
        self.assertEqual(
            self.due(landed, [confirmed])[0], [("Alg.1.2", "unreviewed-marker"), ("Alg.1.1", "context-changed")]
        )

    def test_a_malformed_conversion_is_refused(self):
        self.convert(CONVERSION.replace("to_rule = 2", "to_rule = 1"))
        with self.assertRaisesRegex(aq.AuditQueueError, r"\[\[conversion\]\] #1"):
            aq.read_classifications(self.roadmap)


@NEEDS_STATE
class Validity(Fixture):
    def statements(self, hashes, commit=R4):
        path = self.tmp / "statements.json.gz"
        declarations = {name: {"statement_sha256": digest} for name, digest in hashes.items()}
        path.write_bytes(
            gzip.compress(
                json.dumps(
                    {"schema": aq.STATEMENTS_SCHEMA, "source_commit": commit, "declarations": declarations}
                ).encode()
            )
        )
        return aq.StatementsValidity(aq.read_statements(path))

    def test_a_reconfirmation_replaces_the_earlier_baseline(self):
        r5, unplaced = "5" * 40, "9" * 40
        revisions = {**POSITIONS, r5: 5}
        row = pull(10, "Alg.1.1", revision=R1)
        row["reviewer"] = "reader"

        def relied(digest):
            return [{"name": "Lib.thm", "in": "TauCeti", "statement_sha256": digest}]

        at_a = assessment("a1", "Alg.1.1", "confirms", [("marker", "10")], revision=R2, declarations=relied("a" * 64))
        at_b = assessment(
            "a2",
            "Alg.1.1",
            "confirms",
            [("marker", "10")],
            revision=R3,
            at="2026-12-02T00:00:00Z",
            declarations=relied("b" * 64),
        )
        lost = assessment(
            "a3", "Alg.1.1", "confirms", [("marker", "10")], revision=unplaced, declarations=relied("a" * 64)
        )
        cases = (
            ("still B at R4", [at_a, at_b], {"Lib.thm": "b" * 64}, R4, []),
            ("an unplaced older hash", [at_a, at_b, lost], {"Lib.thm": "b" * 64}, R4, []),
            ("C at R5", [at_a, at_b], {"Lib.thm": "c" * 64}, r5, ["declaration-changed"]),
            ("removed at R5", [at_a, at_b], {}, r5, ["declaration-changed"]),
        )
        for name, records, hashes, commit, want in cases:
            got = self.queue([row], records, revisions=revisions, validity=(self.statements(hashes, commit),))
            self.assertEqual([e["reason"] for e in got], want, name)

    def test_a_later_confirmation_of_a_weaker_earlier_text_is_not_the_baseline(self):
        # A → B strengthened; B confirmed at R2 relying on `2 ≤ 3`; the declaration is weakened to
        # `1 ≤ 3` and an assessment of the historical A text confirms that at R3.
        row = pull(10, "Alg.1.1", revision=R1)
        row["reviewer"] = "reader"
        relied = [{"name": "Lib.thm", "in": "TauCeti", "statement_sha256": "2" * 64}]
        at_b = assessment("a1", "Alg.1.1", "confirms", [("marker", "10")], revision=R2, declarations=relied)
        weaker = [{"name": "Lib.thm", "in": "TauCeti", "statement_sha256": "1" * 64}]
        at_a = assessment(
            "a2", "Alg.1.1", "confirms", [("marker", "10")], revision=R3, fp=OLD, roadmap_commit=R1, declarations=weaker
        )
        change = {"id": "c#section1", "key": "Alg.1.1", "from_fp": OLD, "to_fp": FP, "fp_rule": 1}
        validity = (self.statements({"Lib.thm": "1" * 64}),)
        cases = (
            ("strengthened: B/R2 is the baseline", "strengthened", [at_b, at_a], ["declaration-changed"]),
            ("without the historical record", "strengthened", [at_b], ["declaration-changed"]),
            ("editorial: A/R3 carries and replaces B/R2", "editorial", [at_b, at_a], []),
        )
        for name, kind, records, want in cases:
            got = self.queue([row], records, classifications=[dict(change, kind=kind)], validity=validity)
            self.assertEqual([e["reason"] for e in got], want, name)

    def test_a_confirmed_landing_is_due_again_when_its_declaration_changes_or_goes(self):
        row = pull(10, "Alg.1.1")
        relied = [{"name": "Lib.thm", "in": "TauCeti", "statement_sha256": "d" * 64}]
        confirms = assessment("a1", "Alg.1.1", "confirms", [("marker", "10")], declarations=relied)
        for hashes, due in (({"Lib.thm": "d" * 64}, False), ({"Lib.thm": "e" * 64}, True), ({}, True)):
            got = self.queue([row], [confirms], validity=(self.statements(hashes),))
            self.assertEqual([e["reason"] for e in got], ["declaration-changed"] if due else [], hashes)


@NEEDS_STATE
class Credits(Fixture):
    def test_a_live_credit_from_a_local_clone_is_due_with_its_record_as_evidence(self):
        remote = self.tmp / "claims.git"
        subprocess.run(["git", "init", "--quiet", "--bare", str(remote)], check=True)
        store = cr.Store(str(remote), self.tmp / "cache.git")
        pair = cr.Pair("Alg", "Alg.1.2", 1, FP)
        evidence = {"declarations": [{"name": "Lib.thm", "in": "TauCeti"}], "coverage": "Lib.thm is the section."}
        data = cr.credit_record(pair, repository="org/lib", revision=R2, evidence=evidence, author="writer", now=4000)
        oid = cr.record_credit(store, pair, data)
        ledger = cr.local_ledger(remote)
        self.assertEqual(list(ledger), [pair])
        reviewed = pull(10, "Alg.1.2")
        reviewed["reviewer"] = "reader"
        (entry,) = self.queue([reviewed], ledger=ledger)
        # Only the evidence behind the reason: the reviewed landing is not due.
        self.assertEqual(
            (entry["key"], entry["reason"], entry["evidence"]),
            ("Alg.1.2", "unconfirmed-credit", [{"kind": "credit", "ref": oid}]),
        )

    T0 = 1_765_000_000
    EVIDENCE = {"declarations": [{"name": "Lib.thm", "in": "TauCeti"}], "coverage": "Lib.thm is the section."}

    def credit(self, oid, pair, at, author="writer"):
        data = cr.credit_record(pair, repository="org/lib", revision=R2, evidence=self.EVIDENCE, author=author, now=at)
        return cr.Record(oid * 40, data)

    def test_the_window_is_spent_once_any_credit_was_expired_or_unconfirmed(self):
        pair = cr.Pair("Alg", "Alg.1.2", 1, FP)
        a = self.credit("a", pair, self.T0)
        end = a.data["expires_at"]

        def spent(*others, now=end + 10):
            return cr.pair_state(pair, [a, *others], now).window_spent

        confirm_late = cr.Record("b" * 40, cr.confirmation_record(a.oid, "reader", now=end + 5))
        confirm_early = cr.Record("b" * 40, cr.confirmation_record(a.oid, "reader", now=end - 5))
        withdraw_early = cr.Record("c" * 40, cr.withdrawal_record(a.oid, "writer", "wrong", now=end - 5))
        withdraw_late = cr.Record("c" * 40, cr.withdrawal_record(a.oid, "writer", "wrong", now=end + 5))
        self.assertEqual(cr.pair_state(pair, [a, confirm_late], end + 10).state, "confirmed")
        self.assertTrue(spent(confirm_late))
        self.assertFalse(spent(confirm_early))
        self.assertFalse(spent(withdraw_early))
        self.assertTrue(spent(withdraw_late))
        self.assertTrue(spent())
        self.assertFalse(spent(now=end - 10))
        # A confirmation by the credit's author does not count, so it settles nothing.
        self.assertTrue(spent(cr.Record("b" * 40, cr.confirmation_record(a.oid, "writer", now=end - 5))))

    def test_a_spent_window_at_an_editorially_equal_text_is_not_reopened_by_a_new_credit(self):
        # At OLD, carried editorially to FP, a credit expired (B confirmed beside it, or A itself
        # confirmed after expiring); the confirmed one is rejected at FP; a new live credit at FP
        # must not hold the section for a second window.
        old, new = cr.Pair("Alg", "Alg.1.2", 1, OLD), cr.Pair("Alg", "Alg.1.2", 1, FP)
        a = self.credit("a", old, self.T0)
        b = self.credit("b", old, self.T0 + 10)
        late = a.data["expires_at"] + 5
        now = a.data["expires_at"] + 100
        c = self.credit("d", new, now - 50)
        change = {"id": "c#section1", "key": "Alg.1.2", "kind": "editorial", "from_fp": OLD, "to_fp": FP, "fp_rule": 1}
        section = next(s for s in self.chosen() if s.key == "Alg.1.2")
        for name, confirmed in (("beside", b), ("itself", a)):
            confirmation = cr.Record("c" * 40, cr.confirmation_record(confirmed.oid, "reader", now=late))
            records = (a, b, confirmation) if confirmed is b else (a, confirmation)
            ledger = {old: cr.Chain(confirmation.oid, records), new: cr.Chain(c.oid, (c,))}
            self.write_assessments([assessment("a1", "Alg.1.2", "rejects", [("credit", confirmed.oid)])])
            inputs = aq.Inputs(
                now=now,
                assessments=aq.read_assessments(self.roadmap),
                classifications=[change],
                ledger=ledger,
                revisions=dict(POSITIONS),
                base="main",
            )
            got = aq.gather(section, inputs)
            spent = {chain["fp"]: chain["window_spent"] for chain in got.records["credit_chains"]}
            self.assertEqual(spent, {OLD: True, FP: False}, name)
            self.assertEqual(section_state.effective(section.spec(), got.records).status, "open", name)

    def test_an_unreadable_chain_is_named_and_the_readable_evidence_carried(self):
        pair = cr.Pair("Alg", "Alg.1.2", 1, FP)
        ledger = {pair: cr.Chain("f" * 40, (cr.Record("f" * 40, {"unreadable": "not JSON"}),))}
        reviewed = pull(10, "Alg.1.2")
        reviewed["reviewer"] = "reader"
        (entry,) = self.queue([reviewed], ledger=ledger)
        self.assertEqual(entry["reason"], "malformed-chain")
        self.assertEqual(entry["chains"], [pair.ref])
        self.assertEqual(entry["evidence"], [{"kind": "marker", "ref": "10"}])

    def test_the_command_writes_the_queue_from_local_inputs(self):
        landings = self.tmp / "landings.json"
        landings.write_text(
            json.dumps(
                {"schema": aq.LANDINGS_SCHEMA, "base": "main", "pulls": [pull(10, "Alg.1.1"), pull(11, "Alg.1.2")]}
            )
        )
        self.write_assessments([])
        out = self.tmp / "queue.json"
        args = argparse.Namespace(
            roadmap=self.roadmap,
            lists=None,
            goal=["G"],
            all_goals=False,
            claims=None,
            landings=landings,
            statements=None,
            content=None,
            content_ref="HEAD",
            limit=1,
            out=out,
        )
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(audits_cli.command(args), 0)
        written = json.loads(out.read_text())
        self.assertEqual(written["schema"], "tauceti-audit-queue/v1")
        self.assertEqual([e["key"] for e in written["entries"]], ["Alg.1.1"])
        self.assertIn("no --claims", err.getvalue())
        self.assertIn("1 of 2 due", err.getvalue())
        self.assertNotIn("left out of the marker evidence", err.getvalue())

    def test_the_command_names_the_landings_it_leaves_out_of_the_marker_evidence(self):
        native = {**pull(42, "Alg.1.1", merged_at=1000), "source": "forge.invalid/org/lib"}
        landings = self.tmp / "landings.json"
        landings.write_text(
            json.dumps({"schema": aq.LANDINGS_SCHEMA, "base": "main", "pulls": [native, pull(42, "Alg.1.1")]})
        )
        self.write_assessments([])
        out = self.tmp / "queue.json"
        args = argparse.Namespace(
            roadmap=self.roadmap,
            lists=None,
            goal=["G"],
            all_goals=False,
            claims=None,
            landings=landings,
            statements=None,
            content=None,
            content_ref="HEAD",
            limit=None,
            out=out,
        )
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(audits_cli.command(args), 0)
        (entry,) = json.loads(out.read_text())["entries"]
        self.assertEqual(entry["evidence"], [{"kind": "marker", "ref": "42"}])
        self.assertIn(
            "audits queue: 1 landing(s) outside the repositories an assessment can cite left out of the marker"
            " evidence (an assessment record cites a target marker only in the GitHub content repository or a"
            " repository in TAUCETI_PROGRESS_COMMIT_SOURCES)\n",
            err.getvalue(),
        )


class Landings(unittest.TestCase):
    def test_a_queue_closure_is_verified_only_with_proof(self):
        class Source:
            def __init__(self, proof):
                self.proof, self.asked = proof, []

            def target_queue_landed(self, number, branch):
                self.asked.append((number, branch))
                return self.proof

        rows = [
            {"number": 7, "state": "CLOSED", "baseRefName": "main", "body": body("Alg.1.1")},
            {"number": 8, "state": "CLOSED", "baseRefName": "main", "body": "no marker"},
            {"number": 9, "state": "MERGED", "baseRefName": "main", "body": body("Alg.1.2")},
        ]
        for proof in (True, False):
            source = Source(proof)
            facts = aq.landing_facts(rows, source)
            self.assertEqual([f["verified"] for f in facts], [proof, False, True])
            self.assertEqual(source.asked, [(7, "main")])

    def test_each_landing_names_the_repository_its_source_reads(self):
        class GitHub:
            repo = TAUCETI

        class Repository:
            url = "https://forge.invalid/sub/Org/Lib"

        class Forgejo:
            repository = Repository()

        rows = [{"number": 7, "state": "MERGED", "baseRefName": "main", "body": body("Alg.1.1")}]
        self.assertEqual([f["source"] for f in aq.landing_facts(rows, GitHub())], [aq.CONTENT_SOURCE])
        self.assertEqual([f["source"] for f in aq.landing_facts(rows, Forgejo())], ["forge.invalid/sub/org/lib"])
        # A source that names no repository leaves it to the row: its URL, else GitHub's listing.
        named = [{**rows[0], "url": "https://forge.invalid/org/lib/pulls/7"}, rows[0]]
        self.assertEqual(
            [f["source"] for f in aq.landing_facts(named, object())], ["forge.invalid/org/lib", aq.CONTENT_SOURCE]
        )


class Budget(unittest.TestCase):
    def test_audits_count_this_auditors_records_of_the_last_day_once_each(self):
        now = 1_765_000_000  # 2025-12-06T05:46:40Z
        rows = [
            {"id": "1", "auditor": "Auditor-A", "at": "2025-12-06T00:00:00Z"},
            {"id": "1", "auditor": "auditor-a", "at": "2025-12-06T00:00:00Z"},
            {"id": "2", "auditor": "auditor-a", "at": "2025-12-05T05:46:41Z"},
            {"id": "3", "auditor": "auditor-a", "at": "2025-12-05T05:46:40Z"},
            {"id": "4", "auditor": "auditor-b", "at": "2025-12-06T00:00:00Z"},
        ]
        self.assertEqual(aq.audits_used(rows, "auditor-a", now), 2)
        self.assertEqual(aq.audits_remaining(30, rows, "auditor-a", now), 28)
        self.assertEqual(aq.audits_remaining(2, rows, "auditor-a", now), 0)
        self.assertEqual(aq.audits_remaining(0, [], "auditor-a", now), 0)

    def test_records_on_a_local_branch_are_read(self):
        tmp = Path(tempfile.mkdtemp(prefix="audit-branch-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "TauCetiRoadmap" / "Alg").mkdir(parents=True)
        (tmp / "TauCetiRoadmap" / "Alg" / "ASSESSMENTS.md").write_text(
            assessments_file([assessment("a1", "Alg.1.1", "incomplete", [])])
        )
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
        }
        for cmd in (["init", "--quiet", "-b", "assess/x"], ["add", "-A"], ["commit", "--quiet", "-m", "a"]):
            subprocess.run(["git", "-C", str(tmp), *cmd], check=True, env=env)
        (record,) = aq.assessment_records_at(tmp, "assess/x")
        self.assertEqual(record["verdict"], "incomplete")

    def test_the_daily_setting(self):
        for value, want in (("", 30), ("0", 0), ("12", 12)):
            with patch.dict(os.environ, {"TAUCETI_AUDITS_PER_DAY": value}):
                self.assertEqual(audits_per_day(), want)
        with patch.dict(os.environ, {"TAUCETI_AUDITS_PER_DAY": "-1"}), self.assertRaises(Die):
            audits_per_day()


if __name__ == "__main__":
    unittest.main()
