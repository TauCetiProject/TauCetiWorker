#!/usr/bin/env python3
"""Roadmap reports (docs/roadmap-reports.md): the marker reader and its checks, the checker script and
gh-safe-pr-create's use of it, and the prompts, without GitHub or model access."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import tauceti_worker as tc
from tauceti_worker import roadmap_reports as rr

SHA = "a" * 40
QUOTE = "every rank-one form is equivalent to a {diagonal} chain"
README = "# Quadratic forms\n\nMilestone 2: " + QUOTE.replace(" chain", "\n  chain") + ".\n"


def marker(**fields):
    value = {
        "roadmap": "QuadraticFormInvariants",
        "file": "README.md",
        "roadmap_sha": SHA,
        "anchor": QUOTE,
        "kind": "false-statement",
        "effect": "worked-around",
        "refutes": ["TauCeti.exists_rankOne_equivalent_not_diagonalChain"],
        "replaces": ["TauCeti.diagonalChain_iff_equivalent_of_two_le"],
    }
    value.update(fields)
    value = {key: item for key, item in value.items() if item is not None}
    return rr.PREFIX + json.dumps(value) + "-->"


def body(*markers):
    return "This PR proves the corrected statement.\n\n### Roadmap report\n\nThe README is wrong.\n\n" + "\n".join(
        markers
    )


class Reader(unittest.TestCase):
    def test_a_valid_marker_with_braces_in_its_anchor(self):
        reports, errors = rr.read(body(marker()))
        self.assertEqual(errors, [])
        (report,) = reports
        self.assertEqual(report.anchor, QUOTE)
        self.assertEqual(report.refutes, ("TauCeti.exists_rankOne_equivalent_not_diagonalChain",))

    def test_optional_and_unknown_fields(self):
        reports, errors = rr.read(marker(refutes=None, replaces=None, note="ignored"))
        self.assertEqual(errors, [])
        self.assertEqual(reports[0].refutes, ())

    def test_each_invalid_marker_is_reported_and_the_others_still_count(self):
        cases = {
            rr.PREFIX + "{not json}-->": "not one JSON object",
            rr.PREFIX + "[1]-->": "not a JSON object",
            marker(roadmap="../Secrets"): "`roadmap`",
            marker(roadmap="Representation Theory"): "`roadmap`",
            marker(file="STATUS.md"): "`file`",
            marker(roadmap_sha="abc"): "`roadmap_sha`",
            marker(anchor="x" * 301): "longer than 300",
            marker(anchor="  "): "`anchor`",
            marker(kind="typo"): "`kind`",
            marker(effect="fixed"): "`effect`",
            marker(refutes=[f"TauCeti.n{i}" for i in range(11)]): "`refutes`",
            marker(replaces=["two words"]): "`replaces`",
            marker(roadmap=None): "`roadmap`",
        }
        for bad, expected in cases.items():
            with self.subTest(bad=bad):
                reports, errors = rr.read(body(bad, marker(roadmap="RepresentationTheory/CompactGroups")))
                self.assertEqual([r.roadmap for r in reports], ["RepresentationTheory/CompactGroups"])
                self.assertTrue(any(expected in error for error in errors), errors)

    def test_at_most_five_markers_count(self):
        markers = [marker(anchor=f"statement {i}") for i in range(7)]
        reports, errors = rr.read(body(*markers))
        self.assertEqual([r.anchor for r in reports], [f"statement {i}" for i in range(5)])
        self.assertEqual(len(errors), 2)

    def test_an_unclosed_marker(self):
        self.assertEqual(rr.read(marker()[:-3])[0], [])
        self.assertIn("no closing", rr.read(marker()[:-3])[1][0])

    def test_a_comment_end_inside_the_json_ends_the_marker(self):
        reports, errors = rr.read(marker(anchor="a --> b"))
        self.assertEqual(reports, [])
        self.assertIn("not one JSON object", errors[0])

    # The disagreement cases the review runner's suite (TauCetiReview tests/test_roadmap_reports.py)
    # and the board's reader settled: all three readers refuse these, so whatever this checker calls
    # valid, the board harvests and the review runner accepts.
    AGREED_INVALID = [
        ({"roadmap": "Quadratic-Forms"}, "`roadmap`"),
        ({"roadmap": "1Forms"}, "`roadmap`"),
        ({"roadmap": " QuadraticFormInvariants "}, "`roadmap`"),
        ({"roadmap": "QuadraticFormInvariants/"}, "`roadmap`"),
        ({"roadmap_sha": "A" * 40}, "`roadmap_sha`"),
        ({"roadmap_sha": " " + SHA}, "`roadmap_sha`"),
        ({"roadmap_sha": "abc123"}, "`roadmap_sha`"),
        ({"anchor": "x " + " " * 150 + "y" * 150}, "longer than 300"),
        ({"refutes": "TauCeti.x"}, "`refutes`"),
        ({"refutes": [3]}, "`refutes`"),
        ({"refutes": ["`TauCeti.x`"]}, "`refutes`"),
        ({"refutes": ["TauCeti..x"]}, "`refutes`"),
        ({"refutes": ["TauCeti.x."]}, "`refutes`"),
        ({"refutes": ["TauCeti.<x>"]}, "`refutes`"),
        ({"refutes": ["TauCeti.<counterexample>"]}, "`refutes`"),  # the prompt's placeholder, left in
        ({"replaces": ["@TauCeti.x"]}, "`replaces`"),
        ({"replaces": ["TauCeti.x y"]}, "`replaces`"),
        ({"replaces": [f"TauCeti.x{i}" for i in range(11)]}, "`replaces`"),
        ({"replaces": ["TauCeti." + "x" * 200]}, "`replaces`"),
    ]

    def test_the_readers_agree_on_these(self):
        for fields, expected in self.AGREED_INVALID:
            with self.subTest(fields=fields):
                reports, errors = rr.read(body(marker(**fields), marker(anchor="another")))
                self.assertEqual([r.anchor for r in reports], ["another"])
                self.assertTrue(errors and all(e.startswith("report marker 1: ") for e in errors), errors)
                self.assertTrue(any(expected in e for e in errors), errors)
        for name in ("TauCeti.x", "x", "Set.image_preimage_eq", "TauCeti.α₁'", "TauCeti." + "x" * 192):
            with self.subTest(name=name):
                self.assertEqual(rr.read(body(marker(refutes=[name])))[1], [])
        lean = 'theorem foo {R : Type*} [CommRing R] (x : R) : f {x} = "}"'
        reports, errors = rr.read(body(marker(file="Suggested.lean", anchor=lean)))
        self.assertEqual((len(reports), errors), (1, []))
        self.assertEqual(rr.read("<!--tauceti-roadmap-report:v2 {}-->"), ([], []))

    def test_deep_nesting_is_an_invalid_marker_not_a_crash(self):
        deep = body(rr.PREFIX + "[" * 100000 + "]" * 100000 + "-->", marker())
        reports, errors = rr.read(deep)
        self.assertEqual(len(reports), 1)
        # Whether the decoder raises RecursionError or returns the list depends on the interpreter;
        # either way the marker is refused and nothing raises.
        self.assertRegex(errors[0], "not (one|a) JSON object")
        self.assertRegex(rr.check(deep)[0], "report marker 1: .*not (one|a) JSON object")


class Checks(unittest.TestCase):
    def setUp(self):
        self.roadmaps = Path(tempfile.mkdtemp(prefix="roadmap-reports-"))
        (self.roadmaps / "QuadraticFormInvariants").mkdir()
        (self.roadmaps / "QuadraticFormInvariants" / "README.md").write_text(README)

    def test_the_anchor_is_found_up_to_whitespace(self):
        self.assertEqual(rr.check(body(marker()), self.roadmaps), [])
        self.assertIn("does not occur", rr.check(body(marker(anchor="something else")), self.roadmaps)[0])
        self.assertIn("is not in the roadmap checkout", rr.check(body(marker(roadmap="Other")), self.roadmaps)[0])
        self.assertEqual(rr.check(body(marker(anchor="something else"))), [])  # no checkout, no anchor check

    def test_a_marker_needs_the_visible_section(self):
        self.assertIn("### Roadmap report", rr.check("Text.\n" + marker())[0])
        self.assertEqual(rr.check("A PR with no report."), [])

    def test_the_messages_say_what_each_field_must_be(self):
        """The prompts leave the field rules to the checker, so its messages must suffice on their own."""
        template = marker(roadmap="<folder>", anchor="<quote>", refutes=["TauCeti.<counterexample>"], replaces=None)
        errors = " ".join(rr.check(body(template), self.roadmaps))
        self.assertIn("replace the placeholder in `<folder>`", errors)
        self.assertIn("replace the placeholder in `TauCeti.<counterexample>`", errors)
        self.assertIn("no whitespace, backtick, `<`, `>` or `@`", errors)
        errors = " ".join(rr.read(marker(roadmap_sha="HEAD", anchor="x" * 301, kind="wrong", effect="?"))[1])
        for words in (
            "exactly 40 lowercase hex digits",
            "at most 300 characters: for `Suggested.lean` the declaration's name, for `README.md` a verbatim quote",
            "false-statement, missing-hypothesis, unprovable-pin, wrong-definition, circular-dependency, stale-name",
            "`worked-around` (the PR proves a corrected statement in its place) or `blocked`",
        ):
            self.assertIn(words, errors)
        self.assertIn("copy it verbatim", rr.check(body(marker(anchor="<quote>")), self.roadmaps)[0])

    def test_the_checker_script(self):
        script = REPO / "scripts" / "roadmap-report-check"
        path = self.roadmaps / "body.md"
        path.write_text(body(marker()))
        good = subprocess.run([script, "--roadmaps", self.roadmaps, path], capture_output=True, text=True)
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertIn("1 valid report marker", good.stdout)
        bad = subprocess.run([script], input=body(marker(kind="typo")), capture_output=True, text=True)
        self.assertEqual(bad.returncode, 1)
        self.assertIn("`kind`", bad.stderr)
        deep = subprocess.run([script], input=body(rr.PREFIX + "[" * 100000 + "-->"), capture_output=True, text=True)
        self.assertEqual(deep.returncode, 1)
        self.assertNotIn("Traceback", deep.stderr)
        self.assertIn("not one JSON object", deep.stderr)

    def test_the_pr_wrapper_warns_and_still_opens_the_pr(self):
        bin_dir = self.roadmaps / "bin"
        bin_dir.mkdir()
        (bin_dir / "gh").write_text('#!/bin/sh\necho "created $*"\n')
        (bin_dir / "gh").chmod(0o755)
        env = {k: v for k, v in os.environ.items() if not k.startswith("TAUCETI_")}
        env["PATH"] = f"{bin_dir}:{env['PATH']}"
        script = REPO / "scripts" / "gh-safe-pr-create"
        bad = subprocess.run([script, "--body", body(marker(kind="typo"))], env=env, capture_output=True, text=True)
        self.assertEqual(bad.returncode, 0)
        self.assertIn("created pr create", bad.stdout)
        self.assertIn("malformed; the PR is opened anyway", bad.stderr)
        good = subprocess.run([script, "--body", body(marker())], env=env, capture_output=True, text=True)
        self.assertEqual(good.returncode, 0)
        self.assertNotIn("malformed", good.stderr)
        deep = body(rr.PREFIX + "[" * 100000 + "-->")
        nested = subprocess.run([script, "--body", deep], env=env, capture_output=True, text=True)
        self.assertEqual(nested.returncode, 0)
        self.assertIn("created pr create", nested.stdout)
        self.assertNotIn("Traceback", nested.stderr)


class Round(unittest.TestCase):
    """do_roadmap gives the agent the report section with its roadmap checkout's commit."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="roadmap-report-round-"))
        self.env = patch.dict(
            os.environ,
            {
                "TAUCETI_RESPECT_CLAIMS": "false",
                "TAUCETI_ROADMAP_SKIP": "",
                "TAUCETI_ROADMAP_TARGETS": "",
                "TAUCETI_ROADMAP_REPORT_LABEL": "",
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        work = tc.work_units

        def fetch_ref(repo, dest):
            dest = Path(dest)
            if repo == tc.ROADMAP and not (dest / ".git").exists():
                (dest / "TauCetiRoadmap" / "QuadraticFormInvariants").mkdir(parents=True)
                (dest / "TauCetiRoadmap" / "QuadraticFormInvariants" / "README.md").write_text(README)
                git = ["git", "-C", str(dest), "-c", "user.name=t", "-c", "user.email=t@example.org"]
                subprocess.run([*git, "init", "-q"], check=True)
                subprocess.run([*git, "add", "."], check=True)
                subprocess.run([*git, "commit", "-qm", "roadmap"], check=True)
            dest.mkdir(parents=True, exist_ok=True)
            return True

        for name, value in {
            "ensure_fork": lambda: "alice/TauCeti",
            "claims_repo": lambda: "alice/TauCeti",
            "avoid_list": lambda *_args: "none",
            "fetch_ref": fetch_ref,
            "prepare_checkout": lambda cfg, **_: True,
            "run_agent_host": self.agent,
        }.items():
            patcher = patch.object(work, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.w = types.SimpleNamespace(
            cfg=types.SimpleNamespace(
                state=self.tmp, wid="worker3", checkout=self.tmp / "checkout", logdir=self.tmp / "logs"
            ),
            gh=None,
        )

    def agent(self, cwd, prompt, model, logdir, **_kwargs):
        self.prompt = prompt
        return 0

    def test_the_prompt_carries_the_report_section_and_the_roadmap_commit(self):
        opts = types.SimpleNamespace(agent_name="Claude Code", work_model="claude", source=None)
        c = types.SimpleNamespace(reason="QuadraticFormInvariants", pr=0, head="", progress=None)
        self.assertEqual(tc.work_units.do_roadmap(self.w, None, c, opts, bubble=False), 0)
        sha = tc.work_units.roadmap_head(self.tmp / "refs" / "roadmap")
        self.assertRegex(sha, "^[0-9a-f]{40}$")
        self.assertIn("under a `### Roadmap report` heading", self.prompt)
        self.assertNotIn("## If the roadmap is wrong", self.prompt)
        self.assertIn(f'"roadmap_sha":"{sha}"', self.prompt)
        self.assertIn(
            f'roadmap-report-check" --roadmaps {self.tmp / "refs" / "roadmap" / "TauCetiRoadmap"}', self.prompt
        )
        self.assertNotIn("issue #", self.prompt)

    def test_a_lists_checkout_reports_the_commit_its_lists_were_built_from(self):
        roadmap = self.tmp / "refs" / "roadmap"
        self.round()
        head = subprocess.run(["git", "-C", roadmap, "rev-parse", "HEAD"], capture_output=True, text=True)
        head = head.stdout.strip()
        source = "a" * 40
        for content, expected in {
            source + "\n": source,
            f"  {source}  ": source,
            "not a commit\n": head,
            source.upper(): head,
            source[:39]: head,
            f"{source}\n{source}\n": head,
        }.items():
            with self.subTest(content=content):
                (roadmap / ".lists-source").write_text(content)
                self.assertEqual(tc.work_units.roadmap_head(roadmap), expected)
        (roadmap / ".lists-source").write_text(source)
        self.assertIn(f'"roadmap_sha":"{source}"', self.round())
        (roadmap / ".lists-source").unlink()
        self.assertEqual(tc.work_units.roadmap_head(roadmap), head)
        self.assertEqual(tc.work_units.roadmap_head(self.tmp / "absent"), "")

    def round(self):
        opts = types.SimpleNamespace(agent_name="Claude Code", work_model="claude", source=None)
        c = types.SimpleNamespace(reason="QuadraticFormInvariants", pr=0, head="", progress=None)
        self.assertEqual(tc.work_units.do_roadmap(self.w, None, c, opts, bubble=False), 0)
        return self.prompt

    def test_the_collecting_issue_is_named_only_when_configured(self):
        without = self.round()
        with patch.dict(os.environ, TAUCETI_ROADMAP_REPORT_LABEL="roadmap-reports"):
            with_label = self.round()
        sentence = tc.work_units.report_issue_text("roadmap-reports")
        self.assertIn("it says what each field must be." + sentence + "\n", with_label)
        self.assertEqual(with_label.replace(sentence, ""), without)  # nothing else changes
        self.assertLess(len(sentence.split()), 50)
        self.assertIn("If not even the counterexample can land as a PR", sentence)
        self.assertIn("`effect` `blocked`", sentence)
        for raw in ("", "  ", "-x", "two words", "a'b", "a;rm", "a&b", "$(x)", "a`b", "é", "x" * 51, "a/b"):
            with self.subTest(raw=raw), patch.dict(os.environ, TAUCETI_ROADMAP_REPORT_LABEL=raw):
                self.assertIsNone(tc.config.roadmap_report_label())
                self.assertEqual(self.round(), without)
        for raw in ("roadmap-reports", "reports:collecting", "v1.2_x"):
            with self.subTest(raw=raw), patch.dict(os.environ, TAUCETI_ROADMAP_REPORT_LABEL=raw):
                self.assertEqual(tc.config.roadmap_report_label(), raw)
        # Bubble's repo-scoped REST proxy lets the round read and comment on issues of its own library,
        # so a Bubble round gets the same sentence.
        opts = types.SimpleNamespace(agent_name="Claude Code", work_model="claude", source=None)
        c = types.SimpleNamespace(reason="QuadraticFormInvariants", pr=0, head="", progress=None)
        launched = {}
        with (
            patch.dict(os.environ, TAUCETI_ROADMAP_REPORT_LABEL="roadmap-reports"),
            patch.object(
                tc.work_units, "run_in_bubble", lambda w, target, prompt, opts, **k: launched.update(p=prompt) or 0
            ),
        ):
            self.assertEqual(tc.work_units.do_roadmap(self.w, None, c, opts, bubble=True), 0)
        self.assertIn(sentence, launched["p"])
        self.assertEqual(tc.work_units.report_issue_text(None), "")
        # A Forgejo round posts to the collecting issue of its own forge's library, through the
        # source-bound gh wrapper; Forgejo rounds run on the host, so a Bubble one gets nothing.
        origin = "https://git.example.org"
        forgejo = types.SimpleNamespace(
            repo="TauCetiProject/TauCeti",
            repository=types.SimpleNamespace(
                forge=types.SimpleNamespace(url=origin), url=origin + "/TauCetiProject/TauCeti"
            ),
        )
        with patch.object(tc.worker_sources, "current", lambda: forgejo):
            native = tc.work_units.report_issue_text("roadmap-reports")
            self.assertEqual(tc.work_units.report_issue_text("roadmap-reports", bubble=True), "")
            self.assertEqual(tc.work_units.report_issue_text(None), "")
        self.assertNotEqual(native, sentence)
        self.assertEqual(native.split(": `")[0], sentence.split(": `")[0])  # the same instruction
        self.assertLess(len(native.split()), 56)
        self.assertIn("gh issue list --repo TauCetiProject/TauCeti --label roadmap-reports --limit 1", native)
        with (
            patch.object(tc.worker_sources, "current", lambda: forgejo),
            patch.dict(os.environ, TAUCETI_ROADMAP_REPORT_LABEL="roadmap-reports"),
        ):
            self.assertIn(native, self.round())

    def test_the_rendered_command_comments_only_when_an_issue_carries_the_label(self):
        self.run_command(
            tc.work_units.report_issue_text("roadmap-reports"),
            "api repos/TauCetiProject/TauCeti/issues?labels=roadmap-reports&state=open&per_page=1 --jq .[].number",
        )
        with patch.object(tc.worker_sources, "current", lambda: types.SimpleNamespace(repo="TauCetiProject/TauCeti")):
            native = tc.work_units.report_issue_text("roadmap-reports")
        self.run_command(
            native,
            "issue list --repo TauCetiProject/TauCeti --label roadmap-reports --limit 1 --json number --jq .[].number",
        )

    def run_command(self, sentence, lookup):
        """Run the sentence's command against a fake gh that finds an issue only when FOUND is set."""
        command = sentence[sentence.index("`n=$(") + 1 : sentence.rindex("`")].replace("<file>", "report.md")
        bin_dir = self.tmp / "fake-gh"
        bin_dir.mkdir(exist_ok=True)
        (bin_dir / "gh").write_text(
            '#!/bin/sh\necho "$*" >> calls.txt\ncase "$*" in *--label*|*labels=*) printf "%s" "$FOUND";; esac\n'
        )
        (bin_dir / "gh").chmod(0o755)
        comment = "api repos/TauCetiProject/TauCeti/issues/17/comments -F body=@report.md"
        for found, calls in (("", [lookup]), ("17", [lookup, comment])):
            with self.subTest(found=found, lookup=lookup):
                (self.tmp / "calls.txt").unlink(missing_ok=True)
                env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", FOUND=found)
                subprocess.run(["bash", "-c", command], cwd=self.tmp, env=env)
                self.assertEqual((self.tmp / "calls.txt").read_text().splitlines(), calls)


class ForgejoWrapper(unittest.TestCase):
    """What the Forgejo sentence relies on in the source-bound gh wrapper and its Tools emulation."""

    def test_the_lookup_is_an_emulated_issue_listing_filtered_by_label(self):
        from tauceti_tools.forge import Forge, Forgejo, RepositoryRef
        from tauceti_tools.forge_command import parse_command

        command = parse_command(
            ["issue", "list", "--repo", "TauCetiProject/TauCeti", "--label", "roadmap-reports", "--limit", "1"]
            + ["--json", "number", "--jq", ".[].number"]
        )
        self.assertEqual(command.key, ("issue", "list"))
        self.assertEqual(command.options["label"], ["roadmap-reports"])
        forge = Forge("forgejo", "https://git.example.org")
        api = Forgejo(forge)
        label = [{"name": "roadmap-reports"}]
        pages = [
            [
                {"number": 9, "labels": label, "pull_request": {"merged": False}},  # a labelled PR is skipped
                {"number": 8, "labels": [], "pull_request": None},
                {"number": 7, "labels": label, "pull_request": None},
                {"number": 6, "labels": label, "pull_request": None},
            ]
        ]
        with patch.object(api, "pages", lambda path, **_options: iter(pages)):
            rows = api.issues(RepositoryRef(forge, "TauCetiProject/TauCeti"), limit=1, labels=["roadmap-reports"])
        self.assertEqual([row["number"] for row in rows], [7])

    def test_the_comment_is_posted_by_the_wrapper_itself(self):
        from unittest.mock import Mock

        from tauceti_tools.forge_command import parse_command

        from tauceti_worker.source_cli import api_command

        report = Path(tempfile.mkdtemp(prefix="roadmap-report-forgejo-")) / "report.md"
        report.write_text("### Roadmap report\n\nA known error.\n" + marker(effect="blocked"))
        source = Mock(repo="TauCetiProject/TauCeti")
        source.repository.forge.url = "https://git.example.org"
        source.api.request.return_value = {"id": 5}
        endpoint = "repos/TauCetiProject/TauCeti/issues/17/comments"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(api_command(parse_command(["api", endpoint, "-F", f"body=@{report}"]), source), 0)
        source.api.request.assert_called_once_with("POST", endpoint, {"body": report.read_text()})


class Wiring(unittest.TestCase):
    def test_every_prompt_variant_points_the_roadmap_rule_at_the_report(self):
        prompts = REPO / "prompts"
        for name in ("roadmap.md", "fix.md", "fix-ci.md", "bump.md", "rebase.md", "lint-repair.md"):
            for path in (prompts / name, prompts / "v0" / name):
                with self.subTest(path=path):
                    text = path.read_text()
                    self.assertIn("Never write to the roadmaps.", text)
                    self.assertEqual(name == "roadmap.md", "roadmap-report-check" in text)  # brief, authoring only
                    if name == "roadmap.md":
                        self.assertIn("Never downgrade to a lookalike: a weakened statement", text)
        staged = (Path("/srv/state/refs/roadmap"), "c" * 40)
        for roadmap, bubble, words in (
            (staged, True, '"/opt/round/roadmap-report-check" --roadmaps /opt/roadmap/TauCetiRoadmap <file>'),
            (
                staged,
                False,
                f'`/srv/state/refs/roadmap/TauCetiRoadmap`; the line is `<!--tauceti-roadmap-report:v1 {{"roadmap":"<folder>","file":"README.md","roadmap_sha":"{"c" * 40}"',
            ),
            (None, True, "No roadmap checkout is staged this round: leave the marker out"),
        ):
            outcome = tc.agents.fill_prompt(
                prompts / "pr-outcome.md",
                PR=5,
                HEAD="b" * 40,
                ROADMAP_CHECKOUT=tc.work_units.repair_roadmap_text(roadmap, bubble),
                CLOSE_AUTHORITY="",
                DESCRIPTION_COMMAND="",
            )
            self.assertIn("### Roadmap report", outcome)
            self.assertIn("do not weaken the PR's statement to fit", outcome)
            self.assertIn(words, outcome)
            self.assertNotIn("gh api repos/TauCetiProject/TauCetiRoadmap", outcome)

    def test_a_repair_that_cannot_edit_the_description_reports_on_the_collecting_issue(self):
        staged = (Path("/srv/state/refs/roadmap"), "c" * 40)
        base = tc.work_units.repair_roadmap_text(staged, True)
        self.assertEqual(tc.work_units.repair_roadmap_text(staged, True, None), base)
        routed = tc.work_units.repair_roadmap_text(staged, True, "roadmap-reports")
        added = routed[len(base) :]
        self.assertTrue(routed.startswith(base))
        self.assertLess(len(added.split()), 47)
        self.assertIn("If your workspace cannot edit the description", added)
        self.assertIn(tc.work_units.collecting_issue_command("roadmap-reports", None), added)  # one command
        self.assertNotIn("blocked", added)
        outcome = tc.agents.fill_prompt(
            REPO / "prompts" / "pr-outcome.md",
            PR=5,
            HEAD="b" * 40,
            ROADMAP_CHECKOUT=routed,
            CLOSE_AUTHORITY="",
            DESCRIPTION_COMMAND=tc.agents.description_command(5),
        )
        self.assertIn("give the corrected text there", outcome)
        self.assertIn(added, outcome)
        # No checkout means no marker, so nothing to route; Forgejo lets the poster edit the description.
        self.assertEqual(
            tc.work_units.repair_roadmap_text(None, True, "roadmap-reports"),
            tc.work_units.repair_roadmap_text(None, True),
        )
        forgejo = types.SimpleNamespace(
            repo="TauCetiProject/TauCeti", repository=types.SimpleNamespace(forge=types.SimpleNamespace(kind="forgejo"))
        )
        with patch.object(tc.worker_sources, "current", lambda: forgejo):
            self.assertEqual(
                tc.work_units.repair_roadmap_text(staged, False, "roadmap-reports"),
                tc.work_units.repair_roadmap_text(staged, False),
            )
            self.assertEqual(tc.agents.description_command(5), "")

    def test_the_checker_is_staged_for_bubble(self):
        tmp = Path(tempfile.mkdtemp(prefix="roadmap-report-bubble-"))
        cfg = types.SimpleNamespace(state=tmp / "state", home=tmp / "home", wid="w", logdir=tmp / "logs")
        with (
            patch.dict(os.environ, TAUCETI_AGENT_ECHO="1"),
            patch.object(tc.agents, "ensure_bubble_home", lambda _cfg: dict(os.environ)),
            patch.object(tc.agents, "_bubble_pop", lambda _cfg, _env: None),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            tc.run_in_bubble(
                types.SimpleNamespace(cfg=cfg),
                tc.TAUCETI,
                "",
                types.SimpleNamespace(work_model="claude"),
                inner_cmd="true",
            )
        staged = cfg.state / "bubble-round"
        check = subprocess.run(
            [staged / "roadmap-report-check"], input=body(marker()), capture_output=True, text=True, cwd=tmp
        )
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertTrue((staged / "roadmap_reports.py").is_file())


if __name__ == "__main__":
    unittest.main()
