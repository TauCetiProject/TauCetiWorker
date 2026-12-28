#!/usr/bin/env python3
"""Candidate run diagnostics (tauceti_queue.diagnostics): the source findings read from a failed
build job's log with bors-ng's `priv/failure_diagnostics.py` patterns, mapped to the controller's
`kind`/`module`/`message` records, and the infrastructure findings taken from the run and jobs.

Covered: compiler errors in both the Lean and Lake forms with timestamps and ANSI stripped,
duplicate declarations from the audit driver and the axioms script, environment linter locations
(ranged, module-only, unknown), the failed-targets fallback used only without located findings,
deduplication, a lost runner, the member review-size policy's per-member rejection records, and
cancellation, timeouts and a failed finalizer as infrastructure.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import json
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from tauceti_queue import diagnostics as d  # noqa: E402


def kinds(findings):
    return [(f["kind"], f["module"]) for f in findings]


class ParseLog(unittest.TestCase):
    def test_import_header_findings_are_located_source_errors(self):
        missing = (
            "TauCeti/Probability/MarkovChain/ClosedClass.lean: missing project import "
            "TauCeti.Probability.Kernel.ClosedClass: expected TauCeti/Probability/Kernel/ClosedClass.lean "
            "in the exact candidate source tree (add the source or fix the import)"
        )
        messages = [
            "Lean import header does not parse at 2:1: unexpected token",
            "Lake import header does not parse: unexpected token",
            "does not opt into the module system (no leading module header)",
            "`meta import Mathlib.X` is not allowed: TauCeti/ holds no metaprogramming",
            "direct metaprogramming import Lean is not allowed: import mathematical modules",
            "ambiguous project imports: Lean and Lake disagree",
        ]
        findings = d.parse_log(
            ["2026-11-08T06:09:55.0786175Z " + missing, missing]
            + ["TauCeti.lean: " + message for message in messages]
            + ["check-imports: Lean header driver exited 1: missing executable"]
        )
        self.assertEqual(len(findings), 7)
        self.assertEqual(findings[0]["module"], "TauCeti.Probability.MarkovChain.ClosedClass")
        self.assertEqual(findings[0]["message"], missing)
        self.assertTrue(all(f["kind"] == "compiler" and f["reason"] == "import_header" for f in findings))
        self.assertTrue(all(f["module"] == "TauCeti" for f in findings[1:]))
        self.assertEqual(d.parse_log(["../TauCeti/A.lean: missing project import TauCeti.B"]), [])

    def test_linter_timeout_preserves_the_actual_failure_message(self):
        line = "LINT-ENV: FAIL — driver/linter failure: no lint report header found (lean exit 124)"
        findings = d.parse_log([line])
        self.assertEqual(kinds(findings), [("lint", "")])
        self.assertEqual(findings[0]["message"], line)

    def test_compiler_errors(self):
        lines = [
            "2026-11-04T04:20:00.1234567Z \x1b[31merror: TauCeti/Algebra/Group/Basic.lean:12:3: error: unknown identifier\x1b[0m",
            "2026-11-04T04:20:00.2Z TauCeti/Algebra/Group/Basic.lean:12:3: error: unknown identifier",
            "2026-11-04T04:20:01.1Z error: TauCeti/Topology/Open.lean:7:1:",
            "2026-11-04T04:20:02.1Z TauCeti/Topology/Open.lean:9:1: warning: unused variable",
            "2026-11-04T04:21:00.1Z error: build failed",
        ]
        findings = d.parse_log(lines)
        self.assertEqual(
            kinds(findings), [("compiler", "TauCeti.Algebra.Group.Basic"), ("compiler", "TauCeti.Topology.Open")]
        )
        self.assertEqual(
            (findings[0]["path"], findings[0]["line_number"], findings[0]["column"]),
            ("TauCeti/Algebra/Group/Basic.lean", 12, 3),
        )
        self.assertNotIn("\x1b", findings[0]["message"])
        self.assertFalse(findings[0]["message"].startswith("2026-"))

    def test_lint_script_lines_in_the_compiler_shape_are_lint(self):
        lines = [
            "2026-11-19T04:20:00.1Z TauCeti/Topology/Covering/Quotient.lean:186:0: error: dot-notation namespace lint: "
            "TauCeti.IsQuotientCoveringMap.foo puts a Mathlib type's namespace inside `namespace TauCeti`",
            "2026-11-19T04:20:01.1Z error: TauCeti/Algebra/Basic.lean:12: Line has more than 100 characters",
            "2026-11-19T04:20:02.1Z TauCeti/Algebra/Basic.lean:14:3: error: unknown identifier",
        ]
        findings = d.parse_log(lines)
        self.assertEqual(
            [(f["kind"], f["module"], f.get("linter")) for f in findings],
            [
                ("lint", "TauCeti.Topology.Covering.Quotient", "dot-notation"),
                ("lint", "TauCeti.Algebra.Basic", "style"),
                ("compiler", "TauCeti.Algebra.Basic", None),
            ],
        )
        self.assertEqual(findings[0]["declaration"], "TauCeti.IsQuotientCoveringMap.foo")
        self.assertEqual((findings[1]["path"], findings[1]["line_number"]), ("TauCeti/Algebra/Basic.lean", 12))

    def test_the_style_lints_text_checks_are_located_in_its_own_output(self):
        """TauCetiTools `long_lines.py` and `verso_docstrings.py` print `path:line: message`, with no `error:`."""
        lines = [
            "TauCeti/Algebra/Hopf/Pseudocharacter.lean:48: line has 104 characters, more than 100",
            "TauCeti/A.lean: Copyright too short!",
        ]
        self.assertEqual(d.parse_log(lines), [], "not read outside the style lint's output")
        found = d.header_style_findings(lines)
        self.assertEqual(
            [(f["module"], f["path"], f["linter"], f["declaration"], f.get("line_number")) for f in found],
            [
                (
                    "TauCeti.Algebra.Hopf.Pseudocharacter",
                    "TauCeti/Algebra/Hopf/Pseudocharacter.lean",
                    "style",
                    "line 48: line has 104 characters, more than 100",
                    48,
                ),
                ("TauCeti.A", "TauCeti/A.lean", "style", "Copyright too short!", None),
            ],
        )
        # Lake and Lean print lines of that shape too; the checks that print findings exit nonzero.
        self.assertEqual(
            [f["declaration"] for f in d.header_style_findings(lines, failed=False)], ["Copyright too short!"]
        )

    def test_forbidden_source_tokens_name_the_module(self):
        # Run 47647586509 (batch 1560): the sandboxed build's `check_source_options.py` step on `pr/`.
        tail = (
            "; move tooling to scripts/ (only local macros and the whole-line `set_option doc.verso true` "
            "are allowed). Strings, quoted names, and comments containing double quotes are checked conservatively."
        )
        lines = [
            "2026-12-06T12:10:01.1Z pr/TauCeti/Algebra/Category/Grp/FunctorTensor.lean:166: "
            "forbidden library source token(s): macro" + tail,
            "2026-12-06T12:10:01.2Z pr/TauCeti/Algebra/Category/Grp/FunctorTensor.lean:175: "
            "forbidden library source token(s): macro" + tail,
            "pr/TauCeti/Algebra/Category/Grp/FunctorTensor.lean:175: forbidden library source token(s): macro" + tail,
            "TauCeti/Topology/Basic.lean:3: forbidden library source token(s): elab, set_option" + tail,
            "pr/TauCeti.lean:9: forbidden library source token(s): run_cmd" + tail,
            "../pr/TauCeti/A.lean:1: forbidden library source token(s): macro",
            "pr/TauCeti/A.lean:" + "9" * 20 + ": forbidden library source token(s): macro",
        ]
        findings = d.parse_log(lines)
        self.assertEqual(
            [(f["kind"], f["module"], f.get("linter"), f.get("line_number")) for f in findings],
            [
                ("lint", "TauCeti.Algebra.Category.Grp.FunctorTensor", "source-options", 166),
                ("lint", "TauCeti.Algebra.Category.Grp.FunctorTensor", "source-options", 175),
                ("lint", "TauCeti.Topology.Basic", "source-options", 3),
            ],
        )
        self.assertEqual(findings[0]["path"], "TauCeti/Algebra/Category/Grp/FunctorTensor.lean")
        self.assertTrue(findings[0]["declaration"].startswith("line 166: forbidden library source token(s): macro;"))
        self.assertTrue(findings[0]["message"].startswith("pr/TauCeti/Algebra/Category/Grp/FunctorTensor.lean:166:"))
        self.assertIn("elab, set_option", findings[2]["declaration"])

    def test_import_boundary_guard_hits_name_the_module(self):
        lines = [
            "pr/TauCeti/Algebra/Basic.lean:5:import TauCetiReview.Foo",
            "pr/TauCeti/Order/Basic.lean:12:  import TauCetiRoadmap.Bar",
            "::error::TauCeti/ must not import TauCetiRoadmap or TauCetiReview",
        ]
        findings = d.parse_log(lines)
        self.assertEqual(
            [(f["kind"], f["module"], f.get("linter"), f.get("line_number")) for f in findings],
            [
                ("lint", "TauCeti.Algebra.Basic", "import-boundary", 5),
                ("lint", "TauCeti.Order.Basic", "import-boundary", 12),
            ],
        )
        # Only the guard's packages: an ordinary import in that shape must not hide the failed targets.
        fallback = d.parse_log(
            ["pr/TauCeti/A.lean:5:import Mathlib.Data.Nat.Basic", d.FAILED_TARGETS_HEADER, "- TauCeti.B"]
        )
        self.assertEqual(kinds(fallback), [("compiler", "TauCeti.B")])
        self.assertEqual(
            findings[0]["declaration"],
            "line 5: import TauCetiReview.Foo: the library must not import the roadmap or TauCetiReview",
        )

    def test_audits(self):
        lines = [
            "audit-driver: import TauCeti.A.B failed, environment already contains 'Foo.bar' from TauCeti.C.D",
            "duplicate-declarations: Foo.baz is declared in both Mathlib.X and TauCeti.E.F",
            "duplicate-declarations: Foo.qux is declared in both Mathlib.X and Mathlib.Y",
        ]
        findings = d.parse_log(lines)
        self.assertEqual(
            kinds(findings), [("audit", "TauCeti.A.B"), ("audit", "TauCeti.C.D"), ("audit", "TauCeti.E.F")]
        )
        self.assertEqual(findings[0]["declaration"], "Foo.bar")
        self.assertEqual(findings[2]["path"], "TauCeti/E/F.lean")

    def test_audit_collision_with_a_dependency_names_the_project_module(self):
        # A Mathlib bump added a declaration the project already defines (batch 459, run 44442676966).
        line = (
            "2026-11-19T05:05:47.8653067Z audit-driver: import TauCeti.Topology.Algebra.Algebra.Unitization failed, "
            "environment already contains 'Unitization.continuous_iff' from Mathlib.Analysis.Normed.Algebra.Unitization"
        )
        [finding] = d.parse_log([line])
        self.assertEqual(kinds([finding]), [("audit", "TauCeti.Topology.Algebra.Algebra.Unitization")])
        self.assertEqual(finding["path"], "TauCeti/Topology/Algebra/Algebra/Unitization.lean")
        self.assertEqual(finding["declaration"], "Unitization.continuous_iff")
        self.assertIn("Mathlib.Analysis.Normed.Algebra.Unitization", finding["message"])

    def test_environment_linter(self):
        payload = {
            "version": 1,
            "complete": True,
            "findings": [
                {
                    "linter": "docBlame",
                    "declaration": "foo",
                    "path": "TauCeti/Lint/Target.lean",
                    "line": 3,
                    "column": 1,
                },
                {"linter": "docBlame", "declaration": "bar", "path": "TauCeti/Lint/Other.lean"},
                {"linter": "docBlame", "declaration": "baz", "unknown": "no_location"},
                {"linter": "docBlame", "declaration": "bad", "path": "../etc/passwd"},
            ],
        }
        findings = d.parse_log([d.ENV_LOCATIONS + json.dumps(payload)])
        self.assertEqual(
            kinds(findings), [("lint", "TauCeti.Lint.Target"), ("lint", "TauCeti.Lint.Other"), ("lint", "")]
        )
        self.assertEqual(findings[0]["line_number"], 3)
        self.assertEqual(findings[2]["unknown"], "no_location")
        self.assertEqual(d.parse_log([d.ENV_LOCATIONS + "not json"]), [])
        self.assertEqual(d.parse_log([d.ENV_LOCATIONS + json.dumps({"version": 2, "findings": []})]), [])

    def test_failed_targets_fallback_only_without_located_findings(self):
        targets = ["Some required targets logged failures:", "- TauCeti.A.B", "- TauCeti.C.D", "error: build failed"]
        findings = d.parse_log(targets)
        self.assertEqual(kinds(findings), [("compiler", "TauCeti.A.B"), ("compiler", "TauCeti.C.D")])
        self.assertFalse(findings[0]["located"])
        located = d.parse_log(["TauCeti/A/B.lean:1:1: error: x", *targets])
        self.assertEqual(kinds(located), [("compiler", "TauCeti.A.B")])
        self.assertNotIn("located", located[0])

    def test_fail_fast_canceled_imports_are_no_findings(self):
        # Batch 1786's staging log (candidate run 50350652997): one type mismatch, then the importers of
        # Mathlib modules whose jobs `--fail-fast` canceled. Both modules exist at the pin.
        stamp = "2026-12-18T18:30:38.1602521Z "
        commutator = "TauCeti/Algebra/Lie/UniversalEnveloping/Commutator/Basic.lean"
        log = [
            "✖ [131427/134078] Building TauCeti.Algebra.Lie.UniversalEnveloping.Commutator.Basic (3.9s)",
            f"error: {commutator}:79:64: Application type mismatch: The argument",
            stamp + "⊘ [131437/134082] Canceled TauCeti.Geometry.Symplectic.Hamiltonian.MomentMap.EquivariantFormality",
            "✖ [132704/134160] Running TauCeti.RingTheory.Idempotented.Center",
            "error: TauCeti/RingTheory/Idempotented/Center.lean: bad import 'Mathlib.Algebra.Ring.CentroidHom'",
            "✖ [132879/134337] Running TauCeti.RingTheory.Perfectoid.BDeRham.Valuation",
            "error: TauCeti/RingTheory/Perfectoid/BDeRham/Valuation.lean: bad import 'Mathlib.RingTheory.Perfectoid.BDeRham'",
            # A project importer of a module that failed only by a canceled import is canceled too.
            "✖ [132881/134337] Running TauCeti.RingTheory.Perfectoid.BDeRham.CompletionEquiv",
            "error: TauCeti/RingTheory/Perfectoid/BDeRham/CompletionEquiv.lean: "
            "bad import 'TauCeti.RingTheory.Perfectoid.BDeRham.Valuation'",
            "Some required targets logged failures:",
            "- TauCeti.Algebra.Lie.UniversalEnveloping.Commutator.Basic",
            "- TauCeti.RingTheory.Idempotented.Center",
            "error: build failed",
        ]
        findings = d.parse_log(log)
        self.assertEqual(kinds(findings), [("compiler", "TauCeti.Algebra.Lie.UniversalEnveloping.Commutator.Basic")])
        self.assertEqual(findings[0]["line_number"], 79)
        # Lake's cancellation trace marks the build as cancelled just as a `⊘` job line does.
        traced = [line for line in log if "⊘" not in line]
        traced.insert(2, "trace: canceled after earlier build failure")
        self.assertEqual(kinds(d.parse_log(traced)), kinds(findings))
        # Without the located error, only the failed target that broke on its own is left.
        unlocated = [line for line in log if not line.startswith("error: TauCeti/Algebra")]
        self.assertEqual(
            kinds(d.parse_log(unlocated)), [("compiler", "TauCeti.Algebra.Lie.UniversalEnveloping.Commutator.Basic")]
        )
        # A build that canceled nothing keeps every bad import.
        complete = d.parse_log([line for line in log if "⊘" not in line])
        self.assertEqual(
            [(f["module"], f.get("reason")) for f in complete],
            [
                ("TauCeti.Algebra.Lie.UniversalEnveloping.Commutator.Basic", None),
                ("TauCeti.RingTheory.Idempotented.Center", "bad_import"),
                ("TauCeti.RingTheory.Perfectoid.BDeRham.Valuation", "bad_import"),
                ("TauCeti.RingTheory.Perfectoid.BDeRham.CompletionEquiv", "bad_import"),
            ],
        )

    def test_fail_fast_keeps_imports_of_modules_that_failed(self):
        # Under `--fail-fast`, a bad import of a module that failed (missing, broken, or broken by its
        # own import of such a module) is still a finding; one of a canceled module is not.
        log = [
            "⊘ [1/90] Canceled TauCeti.Other",
            "✖ [10/90] Running TauCeti.Old",
            "error: no such file or directory (error code: 2)",
            "  file: /w/TauCeti/Old.lean",
            "✖ [11/90] Running TauCeti.Imp",
            "error: TauCeti/Imp.lean: bad import 'TauCeti.Old'",
            "✖ [12/90] Running TauCeti.Imp.Two",
            "error: TauCeti/Imp/Two.lean: bad import 'TauCeti.Imp'",
            "✖ [13/90] Building TauCeti.Broken (2s)",
            "error: TauCeti/Broken.lean:3:4: unknown identifier 'x'",
            "✖ [14/90] Running TauCeti.UsesBroken",
            "error: TauCeti/UsesBroken.lean: bad import 'TauCeti.Broken'",
            "error: TauCeti/UsesBroken.lean: bad import 'Mathlib.Canceled'",
            "✖ [15/90] Running TauCeti.Mixed",
            "error: TauCeti/Mixed.lean: bad import 'Mathlib.Canceled'",
            "error: TauCeti/Mixed.lean: bad import 'TauCeti.Imp.Two'",
        ]
        self.assertEqual(
            [(f["module"], f["message"]) for f in d.parse_log(log)],
            [
                ("TauCeti.Old", d.MISSING_MESSAGE),
                ("TauCeti.Imp", "bad import 'TauCeti.Old'"),
                ("TauCeti.Imp.Two", "bad import 'TauCeti.Imp'"),
                ("TauCeti.Broken", "error: TauCeti/Broken.lean:3:4: unknown identifier 'x'"),
                ("TauCeti.UsesBroken", "bad import 'TauCeti.Broken'"),
                ("TauCeti.Mixed", "bad import 'TauCeti.Imp.Two'"),
            ],
        )

    def test_fail_fast_canceled_jobs_prove_no_failure(self):
        # A failed job line that Lake's cancellation trace follows (116 of them in batch 1786's log) is a
        # canceled job: an import of it is no finding.
        log = [
            "✖ [10/99] Building TauCeti.Root (2s)",
            "error: TauCeti/Root.lean:1:1: unknown identifier 'x'",
            "✖ [28298/29633] Running TauCeti.Analysis.ODE.Linear",
            "trace: canceled after earlier build failure",
            "✖ [28299/29633] Running TauCeti.A",
            "error: TauCeti/A.lean: bad import 'TauCeti.Analysis.ODE.Linear'",
        ]
        self.assertEqual(kinds(d.parse_log(log)), [("compiler", "TauCeti.Root")])
        # A sampled log (TauCetiTools `ci_log_filter.py` keeps the first five bad imports) can name a
        # failed target whose bad import it dropped. Beside a runner's out-of-memory kill, such a
        # target is no source finding.
        killed = "error: Lean process for /w/TauCeti/Root.lean was killed by signal 9 after 90s, likely out of memory"
        sampled = [
            "✖ [10/99] Building TauCeti.Root",
            killed,
            "⊘ [11/99] Canceled Mathlib.X",
            "✖ [12/99] Running TauCeti.A",
            *[f"error: TauCeti/A.lean: bad import 'Mathlib.Cancel{i}'" for i in range(5)],
            "Some required targets logged failures:",
            "- TauCeti.Root",
            "- TauCeti.A",
            "- TauCeti.B",
            "error: build failed",
        ]
        self.assertEqual([(f["kind"], f["module"]) for f in d.parse_log(sampled)], [("infrastructure", "TauCeti.Root")])

    def test_lean_killed_by_signal_9_is_infrastructure(self):
        module = "TauCeti.GroupTheory.SpecificGroups.Sporadic.Fischer.TwentyTwo.Presentation"
        killed = (
            "2026-11-20T08:40:07.7014941Z error: Lean process for /opt/actions-runner/_work/TauCeti/TauCeti/pr/"
            + d.path_of(module)
            + " was killed by signal 9 after 712s, likely out of memory"
        )
        targets = ["Some required targets logged failures:", "- " + module, "error: build failed"]
        findings = d.parse_log([killed, "error: Lean exited with code 137", *targets])
        self.assertEqual(kinds(findings), [("infrastructure", module)])
        self.assertEqual(findings[0]["reason"], "lean_killed")
        self.assertEqual(findings[0]["path"], d.path_of(module))
        # Another failed target, or a located error elsewhere, is still a source finding.
        other = d.parse_log([killed, *targets[:2], "- TauCeti.A.B", *targets[2:]])
        self.assertEqual(kinds(other), [("compiler", "TauCeti.A.B"), ("infrastructure", module)])
        located = d.parse_log(["TauCeti/A/B.lean:1:1: error: x", killed, *targets])
        self.assertEqual(kinds(located), [("compiler", "TauCeti.A.B"), ("infrastructure", module)])
        # A wall-clock timeout is the module's own failure.
        timeout = killed.replace(
            "was killed by signal 9 after 712s, likely out of memory",
            "exceeded the 3000s wall-clock limit (TERM, then KILL after 30s)",
        )
        self.assertEqual(kinds(d.parse_log([timeout, *targets])), [("compiler", module)])

    def test_dedup_and_runner_loss(self):
        lines = ["TauCeti/A/B.lean:1:1: error: x"] * 3 + [
            "The runner has received a shutdown signal. This can happen when the runner service is stopped."
        ]
        findings = d.parse_log(lines)
        self.assertEqual(kinds(findings), [("compiler", "TauCeti.A.B"), ("infrastructure", "")])
        self.assertEqual(findings[1]["reason"], "runner_lost")
        self.assertEqual(d.parse_log([]), [])
        self.assertEqual(d.parse_log(["info: all good", "error: something else entirely"]), [])

    def test_member_policy_rejections_name_the_member(self):
        head = "a" * 40
        record = {
            "source_pr": 812,
            "source": {"forge": {"kind": "forgejo", "url": "https://forge.invalid"}, "name": "o/r", "id": 9},
            "source_forge": "forgejo:https://forge.invalid",
            "head": head,
            "reasons": ["+3400 added lines (cap 3000)"],
            "additions": 3400,
            "deletions": 3,
            "files": 12,
        }
        lines = [
            "2026-11-16T05:16:00.0000000Z MEMBER-POLICY-REJECTED " + json.dumps(record, sort_keys=True),
            "MEMBER-POLICY-REJECTED " + json.dumps(record, sort_keys=True),
            "MEMBER-POLICY-REJECTED {not json",
            "MEMBER-POLICY-REJECTED " + json.dumps(dict(record, head="not-a-sha")),
            "MEMBER-POLICY-REJECTED " + json.dumps(dict(record, source_pr="812")),
            "::error::source member review-size policy rejected this candidate; inspect source-member-policy.json",
        ]
        [finding] = d.parse_log(lines)
        self.assertEqual((finding["kind"], finding["module"]), ("policy", ""))
        self.assertEqual((finding["source_pr"], finding["member_head"]), (812, head))
        self.assertEqual(finding["source"]["forge"]["kind"], "forgejo")
        self.assertEqual((finding["additions"], finding["files"]), (3400, 12))
        self.assertIn("#812", finding["message"])
        self.assertIn("+3400 added lines", finding["message"])
        # Without the record (older TauCetiTools) nothing is invented.
        self.assertEqual(d.parse_log(lines[-1:]), [])
        # The same number and head on both forges stay two findings, in either order.
        github = dict(record, source_forge="", source=None)
        both = [
            "MEMBER-POLICY-REJECTED " + json.dumps(github, sort_keys=True),
            "MEMBER-POLICY-REJECTED " + json.dumps(record, sort_keys=True),
        ]
        for order in (both, both[::-1]):
            self.assertEqual(sorted(f["source_forge"] for f in d.parse_log(order)), ["", record["source_forge"]])

    def test_message_bound(self):
        finding = d.parse_log(["TauCeti/A/B.lean:1:1: error: " + "x" * 5000])[0]
        self.assertLessEqual(len(finding["message"]), d.MAX_MESSAGE)


class Infrastructure(unittest.TestCase):
    def test_run_and_job_conclusions(self):
        run = {"id": 7, "conclusion": "cancelled"}
        jobs = [
            {"name": "sandboxed-build", "conclusion": "cancelled"},
            {"name": "finalize-merge-group-build", "conclusion": "failure"},
        ]
        findings = d.infrastructure_findings(run, jobs)
        self.assertEqual([f["reason"] for f in findings], ["cancelled", "cancelled", "finalizer_failed"])
        # A stub caller of the reusable pr-build prefixes its job names.
        prefixed = [{"name": "pr-build / finalize-merge-group-build", "conclusion": "failure"}]
        self.assertEqual(
            [f["reason"] for f in d.infrastructure_findings({"id": 7, "conclusion": "failure"}, prefixed)],
            ["finalizer_failed"],
        )
        self.assertTrue(all(f["kind"] == "infrastructure" for f in findings))
        self.assertEqual(
            d.infrastructure_findings(
                {"id": 7, "conclusion": "failure"}, [{"name": "sandboxed-build", "conclusion": "failure"}]
            ),
            [],
        )
        missing = d.infrastructure_findings({"id": 7, "conclusion": "failure"}, [], build_status_posted=False)
        self.assertEqual([f["reason"] for f in missing], ["missing_status"])
        self.assertEqual(d.infrastructure_findings({"id": 7, "conclusion": "success"}, []), [])


if __name__ == "__main__":
    unittest.main()
