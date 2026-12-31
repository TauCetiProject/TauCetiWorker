#!/usr/bin/env python3
"""--roadmap-targets: the list format, live statuses, selection, the claim, the prompt and the wiring,
without GitHub or model access. The fixture is the example in docs/target-lists.md."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import importlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import tauceti_worker as tc
from tauceti_worker import targets as t
from tauceti_worker import worker_manager as wm
from tauceti_worker.github_state import SurveyRows

work = importlib.import_module("tauceti_worker.work_units")
TARGET_MARKER_PRS = tc.GitHub.target_marker_prs  # unpatched, for the one test of the listing itself
EXAMPLE = re.search(r"```markdown\n(.*?)```", (REPO / "docs" / "target-lists.md").read_text(), re.S).group(1)


def marker(area, slug, **extra):
    return f"<!--tauceti-target:v1 {json.dumps({'focus': area, 'id': slug, **extra})}-->"


def github(open_bodies=(), merged=(), older=()):
    """`merged` is what the recent listing returns; the search for one slug also finds `older`."""

    def merged_prs(search, limit):
        rows = merged if "sort:updated-desc" in search else [*merged, *older]
        return [{"number": n, "body": body, "baseRefName": "main"} for n, body in rows]

    return SimpleNamespace(
        open_prs=lambda: [{"number": 900 + i, "body": body} for i, body in enumerate(open_bodies)],
        merged_prs=merged_prs,
    )


def status(targets):
    return {it.slug: it.status for it in targets.items()}


def setUpModule():
    """Credits come from an empty store in a local bare repository: tests make no request to a forge."""
    from tauceti_worker import credits

    tmp = tempfile.TemporaryDirectory(prefix="target-list-credits-")
    unittest.addModuleCleanup(tmp.cleanup)
    root = Path(tmp.name)
    subprocess.run(["git", "init", "--quiet", "--bare", str(root / "claims.git")], check=True)

    def store(_state_dir):
        return credits.Store(str(root / "claims.git"), root / "cache.git", account="test-account")

    local = patch.object(credits, "github_store", side_effect=store)
    local.start()
    unittest.addModuleCleanup(local.stop)


class Format(unittest.TestCase):
    def test_documented_example(self):
        parsed = t.parse_targets(EXAMPLE)
        self.assertEqual(list(parsed.areas), ["MeasureTheory", "Probability"])
        self.assertEqual(
            status(parsed),
            {
                "borel-cantelli": "done",
                "kolmogorov-zero-one": "open",
                "truncation-bounds": "inflight",
                "strong-law": "open",
            },
        )
        law = parsed.find("strong-law")
        self.assertEqual((law.area, law.text), ("Probability", "the strong law"))
        self.assertEqual(law.needs, ("borel-cantelli", "truncation-bounds"))
        self.assertEqual(law.meta, ("serves: G1",))
        self.assertEqual(parsed.find("truncation-bounds").needs, ())
        self.assertTrue(parsed.preamble.startswith("Goal: the strong law"))
        self.assertIsNone(parsed.find("second-moment-route"))

    def test_unmarked_file_and_malformed_lines_are_refused(self):
        with self.assertRaisesRegex(tc.Die, "tauceti-targets:v1"):
            t.parse_targets("## Algebra\n- [ ] `a` — text\n")
        with self.assertRaisesRegex(tc.Die, "malformed item line.*line 3"):
            t.parse_targets("<!-- tauceti-targets:v1 -->\n## Algebra\n- [ ] no slug\n- [ ] `a` - b (needs: c, `d`)\n")
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(tc.Die, "roadmap targets: .*absent.md"):
            t.load_targets(Path(tmp) / "absent.md")

    def test_dependency_graph_is_validated_before_selection(self):
        prefix = "<!-- tauceti-targets:v1 -->\n## Algebra\n"
        for body, error in (
            ("- [ ] `a` — x (needs: missing)\n", "undefined slug.*missing"),
            ("- [ ] `a` — x\n## Topology\n- [ ] `a` — y\n", "duplicate slug.*a"),
            ("- [ ] `a` — x (needs: a)\n", "dependency cycle"),
            ("- [ ] `a` — x (needs: b)\n- [ ] `b` — y (needs: a)\n", "dependency cycle"),
            ("- [ ] `` — x\n", "malformed item|invalid slug"),
            ("- [ ] `a` — x (needs:)\n", "malformed item"),
            ("- [ ] `a` — x (needs: none; needs: none)\n", "malformed item"),
            *[
                (f"- [ ] `{slug}` — x\n", "invalid slug")
                for slug in ("a..b", "x:y", "lemma[1]", "foo.lock", "a~1", "a}", "a.")
            ],
        ):
            with self.subTest(body=body), self.assertRaisesRegex(tc.Die, error):
                t.parse_targets(prefix + body)

    def test_large_valid_graph_does_not_recurse(self):
        text = "<!-- tauceti-targets:v1 -->\n## Algebra\n- [x] `a0` — root\n"
        text += "".join(f"- [ ] `a{i}` — item (needs: a{i - 1})\n" for i in range(1, 1200))
        parsed = t.parse_targets(text)
        self.assertEqual([it.slug for it in t.eligible_items(parsed, "Algebra")], ["a1"])

    def test_offline_inspection_uses_canonical_parser_and_summary(self):
        parsed = t.parse_targets(EXAMPLE)
        info = t.describe_targets(parsed)
        self.assertEqual(info["schema"], "tauceti-target-list/v1")
        self.assertEqual(info["areas"], ["MeasureTheory", "Probability"])
        self.assertEqual(info["summary"], {"total": 4, "done": 1, "inflight": 1, "eligible": 1, "blocked": 1})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "targets.md"
            path.write_text(EXAMPLE)
            output = io.StringIO()
            with contextlib.redirect_stdout(output), patch.object(tc, "pin_github_account", side_effect=AssertionError):
                self.assertEqual(tc.main(["_targets-inspect", "--file", str(path)]), 0)
            self.assertEqual(json.loads(output.getvalue()), info)

    def test_console_inspection_failure_does_not_mutate_runtime_or_scripts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "targets.md"
            path.write_text("<!-- tauceti-targets:v1 -->\n## Algebra\n- [ ] `a` — x (needs: missing)\n")
            output, errors = io.StringIO(), io.StringIO()
            with (
                patch.object(sys, "argv", ["tauceti", "_targets-inspect", "--file", str(path)]),
                contextlib.redirect_stdout(output),
                contextlib.redirect_stderr(errors),
                patch.object(tc, "_ensure_scripts_executable", side_effect=AssertionError("script mutation")),
                patch.object(tc, "report_failure", side_effect=AssertionError("runtime mutation")),
            ):
                self.assertEqual(tc.cli_main(), 2)
            self.assertEqual(output.getvalue(), "")
            self.assertIn("undefined slug", errors.getvalue())


class LiveView(unittest.TestCase):
    def test_unrelated_or_partial_queue_closures_do_not_spend_proof_reads(self):
        listed = t.parse_targets("<!-- tauceti-targets:v1 -->\n## Algebra\n- [ ] `a` — x\n")
        rows = [
            {"number": i + 1, "body": marker("Algebra", f"other{i}"), "baseRefName": "main", "state": "CLOSED"}
            for i in range(200)
        ]
        rows.append(
            {"number": 300, "body": marker("Algebra", "a", partial=True), "baseRefName": "main", "state": "CLOSED"}
        )
        source = SimpleNamespace(target_queue_landed=Mock(return_value=True))
        self.assertEqual(t.verified_landings(listed.items(), rows, source), {})
        source.target_queue_landed.assert_not_called()
        rows.append({"number": 301, "body": marker("Algebra", "a"), "baseRefName": "main", "state": "CLOSED"})
        self.assertEqual(t.verified_landings(listed.items(), rows, source), {("Algebra", "a"): 301})
        source.target_queue_landed.assert_called_once_with(301, "main")
        source.target_queue_landed.reset_mock()
        done = t.overlay_live(listed, set(), {("Algebra", "a")})
        t.verified_landings(done.items(), rows, source)
        source.target_queue_landed.assert_not_called()

    def test_complete_recent_history_does_not_trigger_dependency_searches(self):
        listed = t.parse_targets(
            "<!-- tauceti-targets:v1 -->\n## Algebra\n- [ ] `old` — prerequisite\n- [ ] `next` — result (needs: old)\n"
        )
        source = SimpleNamespace(open_prs=lambda: [], merged_prs=Mock(return_value=t.MergedPRs([], complete=True)))
        t.live_targets(listed, source)
        source.merged_prs.assert_called_once()

    def test_done_and_inflight_items_do_not_search_their_prerequisites(self):
        listed = t.parse_targets(
            "<!-- tauceti-targets:v1 -->\n## Algebra\n- [ ] `old` — prerequisite\n- [ ] `next` — result (needs: old)\n"
        )
        for source in (
            github(open_bodies=[marker("Algebra", "next")]),
            github(merged=[(7, marker("Algebra", "next"))]),
        ):
            source.merged_prs = Mock(wraps=source.merged_prs)
            t.live_targets(listed, source)
            source.merged_prs.assert_called_once()

    def test_old_prerequisite_unlocks_children_on_every_read(self):
        listed = t.parse_targets(
            "<!-- tauceti-targets:v1 -->\n## Algebra\n- [ ] `old` — prerequisite\n- [ ] `next` — result (needs: old)\n"
        )
        source = github(
            merged=[(500 + i, marker("Algebra", f"unrelated{i}")) for i in range(200)],
            older=[(7, marker("Algebra", "old"))],
        )
        for _ in range(2):
            live = t.live_targets(listed, source)
            self.assertEqual(status(live), {"old": "done", "next": "open"})
            self.assertEqual([it.slug for it in t.candidates(live, "auto", ())], ["next"])

    def test_prerequisite_searches_are_bounded_and_start_with_those_ready_to_land(self):
        lines = ["<!-- tauceti-targets:v1 -->", "## Algebra", "- [x] `base` — done", "- [ ] `root` — open"]
        for i in range(60):
            lines.append(f"- [ ] `blocked{i}` — waits (needs: root)")
            lines.append(f"- [ ] `child{i}` — result (needs: blocked{i})")
        lines.append("- [ ] `ready` — may have landed (needs: base)")
        lines.append("- [ ] `last` — result (needs: ready)")
        listed = t.parse_targets("\n".join(lines) + "\n")
        source = github(
            merged=[(500 + i, marker("Algebra", f"unrelated{i}")) for i in range(200)],
            older=[(7, marker("Algebra", "ready"))],
        )
        source.merged_prs = Mock(wraps=source.merged_prs)
        with patch.object(t, "log") as logged:
            live = t.live_targets(listed, source)
        self.assertEqual(status(live)["ready"], "done")
        self.assertEqual(source.merged_prs.call_count, 1 + t.PREREQUISITE_SEARCHES)
        self.assertIn("62 unresolved prerequisite(s)", logged.call_args[0][0])

    def test_remembered_prerequisite_landings_unlock_an_item_with_more_needs_than_one_round_searches(self):
        needs = [f"dep{i}" for i in range(t.PREREQUISITE_SEARCHES + 1)]
        lines = ["<!-- tauceti-targets:v1 -->", "## Algebra", *(f"- [ ] `{d}` — part" for d in needs)]
        lines.append(f"- [ ] `goal` — result (needs: {', '.join(needs)})")
        listed = t.parse_targets("\n".join(lines) + "\n")
        source = github(
            merged=[(500 + i, marker("Algebra", f"unrelated{i}")) for i in range(200)],
            older=[(7 + i, marker("Algebra", d)) for i, d in enumerate(needs)],
        )
        source.merged_prs = Mock(wraps=source.merged_prs)

        def unlocked(**memory):
            return "goal" in [it.slug for it in t.candidates(t.live_targets(listed, source, **memory), "auto", ())]

        with tempfile.TemporaryDirectory() as tmp, patch.object(t, "log"):
            memory = Path(tmp) / t.PREREQUISITES_FILE
            self.assertEqual([unlocked() for _ in range(3)], [False] * 3)
            self.assertEqual([unlocked(memory=memory) for _ in range(2)], [False, True])
            source.merged_prs.reset_mock()
            t.live_targets(listed, source, memory=memory)
            self.assertEqual(source.merged_prs.call_count, 1)  # every landing is remembered

    def test_remembered_landing_is_invalidated_by_its_item_and_revalidated_with_time(self):
        text = "<!-- tauceti-targets:v1 -->\n## Algebra\n- [ ] `old` — prerequisite{}\n- [ ] `next` — result (needs: old)\n"
        recent = [(500 + i, marker("Algebra", f"unrelated{i}")) for i in range(200)]
        with tempfile.TemporaryDirectory() as tmp:
            memory = Path(tmp) / t.PREREQUISITES_FILE
            found = github(merged=recent, older=[(7, marker("Algebra", "old"))])
            self.assertEqual(
                status(t.live_targets(t.parse_targets(text.format("")), found, memory=memory))["old"], "done"
            )
            gone = github(merged=recent)
            gone.merged_prs = Mock(wraps=gone.merged_prs)
            listed = t.parse_targets(text.format(""))
            self.assertEqual(status(t.live_targets(listed, gone, memory=memory))["old"], "done")
            self.assertEqual(gone.merged_prs.call_count, 1)
            excused = t.parse_targets(text.format(" (partial: #7)"))
            self.assertEqual(status(t.live_targets(excused, found, memory=memory))["old"], "open")
            self.assertEqual(status(t.live_targets(listed, found, memory=memory))["old"], "done")
            later = __import__("time").time() + t.REVALIDATE_S + 1
            with patch.object(t.time, "time", return_value=later):
                self.assertEqual(status(t.live_targets(listed, gone, memory=memory))["old"], "open")
            self.assertEqual(status(t.live_targets(listed, gone, memory=memory))["old"], "open")

    def test_a_remembered_landing_of_a_held_item_is_invalidated_by_the_lists_fingerprint_rule(self):
        # A held item is completed only by a marker under the list's own rule (basis_allows); the rule
        # line is not one of the item's clauses, so a change to it alone must still drop the record.
        text = (
            "<!-- tauceti-targets:v1 -->\n<!-- fingerprint-rule: {} -->\n## Algebra\n"
            "- [ ] `old` — prerequisite (fp: 0123456789ab; held: route)\n- [ ] `next` — result (needs: old)\n"
        )
        recent = [(500 + i, marker("Algebra", f"unrelated{i}")) for i in range(200)]
        found = github(merged=recent, older=[(7, marker("Algebra", "old", fp="0123456789ab", fp_rule=1))])
        with tempfile.TemporaryDirectory() as tmp:
            memory = Path(tmp) / t.PREREQUISITES_FILE
            ruled = t.parse_targets(text.format(1))
            self.assertEqual(status(t.live_targets(ruled, found, memory=memory))["old"], "done")
            self.assertEqual(
                status(t.live_targets(t.parse_targets(text.format(2)), found, memory=memory))["old"], "open"
            )
            self.assertEqual(status(t.live_targets(ruled, found, memory=memory))["old"], "done")

    def test_an_expired_landing_is_revalidated_after_its_dependents_leave_the_list(self):
        text = "<!-- tauceti-targets:v1 -->\n## Algebra\n- [ ] `old` — prerequisite\n{}"
        recent = [(500 + i, marker("Algebra", f"unrelated{i}")) for i in range(200)]
        with tempfile.TemporaryDirectory() as tmp:
            memory = Path(tmp) / t.PREREQUISITES_FILE
            found = github(merged=recent, older=[(7, marker("Algebra", "old"))])
            with_next = t.parse_targets(text.format("- [ ] `next` — result (needs: old)\n"))
            self.assertEqual(status(t.live_targets(with_next, found, memory=memory))["old"], "done")
            alone = t.parse_targets(text.format(""))
            gone = github(merged=recent)
            self.assertEqual(status(t.live_targets(alone, gone, memory=memory))["old"], "done")
            later = __import__("time").time() + t.REVALIDATE_S + 1
            with patch.object(t.time, "time", return_value=later):
                live = t.live_targets(alone, gone, memory=memory)
            self.assertEqual(status(live)["old"], "open")
            self.assertEqual([it.slug for it in t.candidates(live, "auto", ())], ["old"])
            self.assertEqual(status(t.live_targets(alone, gone, memory=memory))["old"], "open")

    def test_an_unreadable_prerequisite_record_searches_as_without_one(self):
        listed = t.parse_targets(
            "<!-- tauceti-targets:v1 -->\n## Algebra\n- [ ] `old` — prerequisite\n- [ ] `next` — result (needs: old)\n"
        )
        source = github(
            merged=[(500 + i, marker("Algebra", f"unrelated{i}")) for i in range(200)],
            older=[(7, marker("Algebra", "old"))],
        )
        with tempfile.TemporaryDirectory() as tmp:
            for junk in ("{not json", '{"searched": [1], "landed": 3}', '{"landed": {"Algebra/old": {"print": 1}}}'):
                memory = Path(tmp) / t.PREREQUISITES_FILE
                memory.write_text(junk)
                with patch.object(t, "log"):
                    self.assertEqual(status(t.live_targets(listed, source, memory=memory))["old"], "done")
                self.assertIn("Algebra/old", json.loads(memory.read_text())["landed"])
            blocked = Path(tmp) / "file"
            blocked.write_text("")
            with patch.object(t, "log") as logged:
                live = t.live_targets(listed, source, memory=blocked / t.PREREQUISITES_FILE)
            self.assertEqual(status(live)["old"], "done")
            self.assertIn("cannot record", logged.call_args[0][0])

    def test_a_blocked_prerequisite_is_searched_while_ready_ones_remain(self):
        lines = ["<!-- tauceti-targets:v1 -->", "## Algebra", "- [x] `base` — done", "- [ ] `root` — open"]
        for i in range(3 * t.PREREQUISITE_SEARCHES):
            lines.append(f"- [ ] `ready{i}` — never lands (needs: base)")
            lines.append(f"- [ ] `user{i}` — result (needs: ready{i})")
        lines.append("- [ ] `blocked` — landed long ago (needs: root)")
        lines.append("- [ ] `last` — result (needs: blocked)")
        listed = t.parse_targets("\n".join(lines) + "\n")
        source = github(
            merged=[(500 + i, marker("Algebra", f"unrelated{i}")) for i in range(200)],
            older=[(7, marker("Algebra", "blocked"))],
        )
        source.merged_prs = Mock(wraps=source.merged_prs)
        with patch.object(t, "log"):
            live = t.live_targets(listed, source)
        self.assertEqual(status(live)["blocked"], "done")
        self.assertEqual(source.merged_prs.call_count, 1 + t.PREREQUISITE_SEARCHES)

    def test_remembered_search_times_rotate_through_every_pending_prerequisite(self):
        count = 3 * t.PREREQUISITE_SEARCHES
        lines = ["<!-- tauceti-targets:v1 -->", "## Algebra"]
        for i in range(count):
            lines += [f"- [ ] `p{i}` — never lands", f"- [ ] `u{i}` — result (needs: p{i})"]
        listed = t.parse_targets("\n".join(lines) + "\n")
        source = github(merged=[(500 + i, marker("Algebra", f"unrelated{i}")) for i in range(200)])
        searched = []
        source.merged_prs = Mock(side_effect=lambda search, limit: searched.append(search) or [])
        clock = iter(range(1_000_000, 1_000_010))
        with tempfile.TemporaryDirectory() as tmp, patch.object(t, "log"):
            for _ in range(3):
                with patch.object(t.time, "time", return_value=next(clock)):
                    t.live_targets(listed, source, memory=Path(tmp) / t.PREREQUISITES_FILE)
        items = [s for s in searched if "sort:updated-desc" not in s]
        self.assertEqual(len(items), count)
        self.assertEqual(len(set(items)), count)

    def test_a_search_counts_only_on_the_sources_it_read(self):
        listed = t.parse_targets("<!-- tauceti-targets:v1 -->\n## Algebra\n- [ ] `old` — x\n")
        item = listed.find("old")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / t.PREREQUISITES_FILE
            memory = t.PrerequisiteMemory(path, 100.0, ["forgejo:one"])
            memory.record(item, None)
            memory.save(listed)
            self.assertEqual(t.PrerequisiteMemory(path, 200.0, ["forgejo:one"]).last_searched(item), 100.0)
            both = t.PrerequisiteMemory(path, 200.0, ["forgejo:one", "github:two"])
            self.assertEqual(both.last_searched(item), 0.0)  # never searched on github:two
            both.record(item, None)
            both.save(listed)
            self.assertEqual(t.PrerequisiteMemory(path, 300.0, ["github:two"]).last_searched(item), 200.0)

    def test_a_long_area_is_assigned_with_the_item_and_its_needs_only(self):
        lines = ["<!-- tauceti-targets:v1 -->", "Goal: one theorem.", "## Algebra", "- [x] `base` — the foundation"]
        lines += [f"- [ ] `filler{i}` — {'x' * 60} (needs: base)" for i in range(600)]
        lines.append("- [ ] `goal` — the result (needs: base, filler0)")
        listed = t.parse_targets("\n".join(lines) + "\n")
        text = t.render_assignment(listed, listed.find("goal"))
        self.assertLess(len(text.encode()), 4000)
        self.assertIn("Goal: one theorem.", text)
        self.assertIn("- [ ] `goal` — the result (needs: `base` [x], `filler0` [ ])", text)
        self.assertIn("- [x] `base` — the foundation (needs: none)", text)
        self.assertNotIn("filler1`", text)
        self.assertIn("the entries it needs follow, out of 602 for `Algebra`", text)
        short = t.parse_targets(EXAMPLE)
        item = next(iter(short.items()))
        whole = t.render_assignment(short, item)
        self.assertIn(f"The list's entries for `{item.area}` follow", whole)
        for it in short.areas[item.area]:
            self.assertIn(f"`{it.slug}`", whole)

    def test_an_item_with_too_many_needs_is_assigned_alone(self):
        lines = ["<!-- tauceti-targets:v1 -->", "## Algebra"]
        lines += [f"- [x] `dep{i}` — {'x' * 200}" for i in range(400)]
        lines.append("- [ ] `goal` — the result (needs: " + ", ".join(f"dep{i}" for i in range(400)) + ")")
        listed = t.parse_targets("\n".join(lines) + "\n")
        text = t.render_assignment(listed, listed.find("goal"))
        self.assertIn("The entry for `goal` follows, out of 401 for `Algebra`", text)
        self.assertNotIn("xxxx", text)

    def test_old_partial_or_other_base_does_not_unlock_children(self):
        listed = t.parse_targets(
            "<!-- tauceti-targets:v1 -->\n## Algebra\n- [ ] `old` — prerequisite\n- [ ] `next` — result (needs: old)\n"
        )
        for row in (
            {"number": 7, "body": marker("Algebra", "old", partial=True), "baseRefName": "main"},
            {"number": 7, "body": marker("Algebra", "old"), "baseRefName": "other"},
        ):
            source = SimpleNamespace(open_prs=lambda: [], merged_prs=lambda *a, row=row, **kw: [row])
            live = t.live_targets(listed, source)
            self.assertEqual(status(live)["old"], "open")
            self.assertNotIn("next", [it.slug for it in t.eligible_items(live, "Algebra")])

    def test_old_completion_from_another_source_unlocks_children(self):
        listed = t.parse_targets(
            "<!-- tauceti-targets:v1 -->\n## Algebra\n- [ ] `old` — prerequisite\n- [ ] `next` — result (needs: old)\n"
        )
        live = t.live_targets(listed, github(), [github(older=[(7, marker("Algebra", "old"))])])
        self.assertEqual(status(live)["old"], "done")

    def test_markers(self):
        body = (
            marker("A", "x")
            + marker("A", "y", partial=True)
            + '<!--tauceti-target:v1 {"focus":"A"}-->'
            + "<!--tauceti-target:v1 {bad}-->"
        )
        self.assertEqual(t.marker_keys(body), ({("A", "x"), ("A", "y")}, {("A", "y")}))
        self.assertEqual(t.marker_keys(None), (set(), set()))

    def test_open_and_merged_pull_requests_move_items_forward(self):
        listed = t.parse_targets(EXAMPLE)
        live = t.live_targets(listed, github([marker("MeasureTheory", "kolmogorov-zero-one", partial=True)]))
        self.assertEqual(status(live)["kolmogorov-zero-one"], "inflight")
        merged = [
            (7, marker("Probability", "truncation-bounds")),
            (8, marker("Probability", "strong-law", partial=True)),
        ]
        live = t.live_targets(listed, github(merged=merged))
        self.assertEqual((status(live)["truncation-bounds"], status(live)["strong-law"]), ("done", "open"))
        self.assertEqual(
            status(t.live_targets(listed, github(merged=[(9, marker("Elsewhere", "strong-law"))]))), status(listed)
        )
        excused = t.parse_targets(EXAMPLE.replace("in flight: #1234", "partial: #7, #12"))
        self.assertEqual(status(t.live_targets(excused, github(merged=merged)))["truncation-bounds"], "inflight")
        self.assertEqual(status(t.live_targets(listed, github()))["borel-cantelli"], "done")

    def test_bors_landings_count_as_merged(self):
        rows = [
            {"number": 1, "state": "MERGED", "title": "feat: a", "body": ""},
            {
                "number": 2,
                "state": "CLOSED",
                "title": "[Merged by Bors] - feat: b",
                "body": marker("A", "a"),
                "baseRefName": "main",
            },
            {"number": 3, "state": "CLOSED", "title": "feat: c", "body": ""},
        ]
        gh = tc.GitHub("org/repo")
        gh._gh = Mock(return_value=SimpleNamespace(returncode=0, stdout=json.dumps(rows), stderr=""))
        with (
            patch.dict(os.environ, {"TAUCETI_GITHUB_CACHE_BYPASS": "1"}),
            patch.object(gh, "target_queue_landed", return_value=False) as proof,
        ):
            found = gh.merged_prs(t.MERGED_SEARCH, limit=50)
            self.assertEqual([d["number"] for d in found], [1, 2])
            self.assertEqual(found[1]["state"], "CLOSED")
            proof.assert_not_called()  # Discovery never validates unrelated target markers.
            item = t.TargetItem("A", "a", "open", "x")
            self.assertEqual(t.verified_landings([item], found, gh), {})
            proof.assert_called_once_with(2, "main")
            proof.return_value = True
            self.assertEqual(t.verified_landings([item], found, gh), {("A", "a"): 2})
            argv = gh._gh.call_args.args[0]
            self.assertEqual(argv[argv.index("--state") + 1], "closed")
            self.assertEqual(argv[argv.index("--limit") + 1], "50")
            gh._gh.return_value = SimpleNamespace(returncode=1, stdout="", stderr="HTTP 502")
            with self.assertRaisesRegex(tc.GitHubError, "HTTP 502"):
                gh.merged_prs(t.MERGED_SEARCH)


class Selection(unittest.TestCase):
    def setUp(self):
        self.listed = t.parse_targets(EXAMPLE)

    def slugs(self, targets, only="auto", skip=()):
        return sorted(it.slug for it in t.candidates(targets, only, skip))

    def test_needs_gate_eligibility(self):
        self.assertEqual(self.slugs(self.listed), ["kolmogorov-zero-one"])
        landed = t.overlay_live(self.listed, set(), {("Probability", "truncation-bounds")})
        self.assertEqual(self.slugs(landed), ["kolmogorov-zero-one", "strong-law"])
        self.assertEqual(self.slugs(landed, only="Probability", skip=["Probability"]), ["strong-law"])
        self.assertEqual(self.slugs(landed, only="any", skip=["MeasureTheory"]), ["strong-law"])
        with self.assertRaisesRegex(tc.Die, "undefined slug.*nowhere"):
            t.parse_targets("<!-- tauceti-targets:v1 -->\n## Algebra\n- [ ] `a` — b (needs: `nowhere`)\n")
        mixed = t.parse_targets(
            "<!-- tauceti-targets:v1 -->\n## Algebra\n- [ ] `a` — open\n- [x] `b` — done\n- [ ] `c` — x (needs: a, `b`)\n"
        )
        self.assertEqual(mixed.find("c").needs, ("a", "b"))
        self.assertEqual(self.slugs(mixed), ["a"])

    def test_an_empty_offer_says_why(self):
        for only, skip, why in (
            ("Probability", [], r"in Probability \(1 open item\(s\) wait on needs"),
            ("auto", ["MeasureTheory"], "every area with an eligible item is in --roadmap-skip: MeasureTheory"),
            ("Topology", [], r"in Topology \(no open items\)"),
        ):
            with self.assertRaisesRegex(tc.NoEligibleTarget, why):
                t.candidates(self.listed, only, skip)

    def test_file_order_within_an_area(self):
        text = "<!-- tauceti-targets:v1 -->\n## Algebra\n" + "".join(f"- [ ] `s{i}` — item\n" for i in range(12))
        self.assertEqual(
            [it.slug for it in t.candidates(t.parse_targets(text), "auto", [])], [f"s{i}" for i in range(12)]
        )


class Round(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="target-list-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.path = self.tmp / "targets.md"
        self.path.write_text(EXAMPLE)
        self.status = self.tmp / "status.json"
        env = {
            "TAUCETI_ROADMAP_TARGETS": str(self.path),
            "TAUCETI_RUNTIME_STATUS": str(self.status),
            "TAUCETI_RESPECT_CLAIMS": "false",
            "TAUCETI_ROADMAP_SKIP": "",
        }
        self.prompts = []
        for item in (
            patch.dict(os.environ, env),
            patch.object(work, "ensure_fork", return_value="alice/TauCeti"),
            patch.object(work, "avoid_list", return_value="none"),
            patch.object(
                work, "fetch_ref", side_effect=lambda repo, dest: Path(dest).mkdir(parents=True, exist_ok=True) or True
            ),
            patch.object(work, "prepare_checkout", return_value=True),
            patch.object(work, "claims_repo", return_value="org/claims"),
            patch.object(
                work, "run_agent_host", side_effect=lambda cwd, prompt, *a, **k: self.prompts.append(prompt) or 0
            ),
        ):
            item.start()
            self.addCleanup(item.stop)
        self.claims = SimpleNamespace(begin_target_work=Mock(return_value=0))
        cfg = SimpleNamespace(
            state=self.tmp,
            wid="worker3",
            checkout=self.tmp / "checkout",
            logdir=self.tmp / "logs",
            home=self.tmp / "home",
            quota_cache=self.tmp / "quota",
        )
        self.w = SimpleNamespace(cfg=cfg, gh=github(), claims=self.claims)

    def author(self, area="auto"):
        opts = SimpleNamespace(agent_name="Claude Code", work_model="claude", source=None)
        work.do_roadmap(self.w, None, SimpleNamespace(reason=area, pr=0, head=""), opts, bubble=False)
        return self.prompts[-1]

    def test_the_round_claims_one_item_and_assigns_it(self):
        prompt = self.author()
        self.claims.begin_target_work.assert_called_once_with("MeasureTheory", "kolmogorov-zero-one")
        self.assertIn("- **Your target is assigned: `kolmogorov-zero-one` in `MeasureTheory`.**", prompt)
        self.assertIn('exactly `<!--tauceti-target:v1 {"focus":"MeasureTheory","id":"kolmogorov-zero-one"}-->`', prompt)
        self.assertIn('{"focus":"MeasureTheory","id":"kolmogorov-zero-one","partial":true}', prompt)
        self.assertIn(
            "  - [ ] `kolmogorov-zero-one` — tail events have probability 0 or 1 (serves: G2; needs: `borel-cantelli` [x])",
            prompt,
        )
        self.assertIn("  Goal: the strong law for i.i.d. integrable variables.", prompt)
        self.assertNotIn("truncation-bounds", prompt)
        self.assertLess(prompt.index("## Choose a target"), prompt.index("Your target is assigned"))
        self.assertLess(
            prompt.index("Your target is assigned"),
            prompt.index("- **Choose a concrete target.** Start with `MeasureTheory`"),
        )
        self.assertEqual(json.loads(self.status.read_text())["roadmap_target"], "MeasureTheory/kolmogorov-zero-one")
        required = os.environ["TAUCETI_TARGET_MARKER"]
        complete, partial = required.splitlines()
        self.assertEqual(prompt.count(complete), 1)
        self.assertEqual(prompt.count(partial), 1)
        self.assertEqual(t.marker_keys(complete), ({("MeasureTheory", "kolmogorov-zero-one")}, set()))
        self.assertEqual(t.marker_keys(partial)[1], {("MeasureTheory", "kolmogorov-zero-one")})
        bodies = {
            f"Adds the law.\n\n{complete}\n": 0,
            partial: 0,
            complete.replace("zero-one", "zero-two"): 1,
            complete[: -len("}-->")]: 1,
            complete[: -len("-->")]: 1,
            partial[: -len("}-->")]: 1,
        }
        self.assertEqual({body: self.wrapper(required, body) for body in bodies}, bodies)

    def wrapper(self, required, body):
        """gh-safe-pr-create's verdict on a pull request body, with `true` standing in for gh."""
        if not (self.tmp / "bin").exists():
            (self.tmp / "bin").mkdir()
            (self.tmp / "bin" / "gh").write_text("#!/bin/sh\nexit 0\n")
            (self.tmp / "bin" / "gh").chmod(0o755)
        env = {"PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}", "TAUCETI_TARGET_MARKER": required}
        script = REPO / "scripts" / "gh-safe-pr-create"
        return subprocess.run([script, "--body", body], env=env, capture_output=True).returncode

    def test_roadmap_attribution_matches_canonical_labeler(self):
        """gh-safe-pr-create filters citations through canonical active/Completed areas like roadmap_label.py."""
        import importlib.resources

        if not (self.tmp / "bin").exists():
            (self.tmp / "bin").mkdir()
            (self.tmp / "bin" / "gh").write_text("#!/bin/sh\nexit 0\n")
            (self.tmp / "bin" / "gh").chmod(0o755)
        roadmap_root = self.tmp / "roadmap-checkout"
        for rel in (
            "TauCetiRoadmap/ModelCategoryTheory/README.md",
            "TauCetiRoadmap/ModelCategoryTheory/KanQuillen/README.md",
            "TauCetiRoadmap/QuantumErrorCorrection/README.md",
            "TauCetiRoadmap/TopologicalQuantumOrderAndSpectralStability/README.md",
            "TauCetiRoadmap/FiniteGroupLatticeAnyons/README.md",
            "TauCetiRoadmap/PDE/README.md",
            "Completed/ArchivedArea/README.md",
        ):
            p = roadmap_root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("# roadmap\n")

        scripts_dir = str(importlib.resources.files("tauceti_tools") / "assets" / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import roadmap_label as rl

        areas = rl.canonical_areas(roadmap_root)
        env = {
            "PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}",
            "TAUCETI_ROADMAP_CHECKOUT": str(roadmap_root),
        }
        script = REPO / "scripts" / "gh-safe-pr-create"

        def run_body(body, *, with_checkout=True):
            run_env = env if with_checkout else {"PATH": env["PATH"]}
            return subprocess.run([script, "--body", body], env=run_env, capture_output=True, text=True)

        cases = [
            # Nested sub-roadmap (KanQuillen) and non-roadmap capitalized paths must NOT false-reject.
            (
                "nested-subroadmap",
                "Advances TauCetiRoadmap/ModelCategoryTheory/KanQuillen/README.md and cites "
                "`TauCetiTools/README.md`, `Mathlib/README.md`, and "
                "https://github.com/TauCetiProject/TauCetiRoadmap/blob/main/"
                "TauCetiRoadmap/ModelCategoryTheory/README.md.\n\n"
                "Roadmap: ModelCategoryTheory\n"
                '<!--tauceti-target:v1 {"focus":"ModelCategoryTheory","id":"kan-quillen"}-->\n',
                0,
            ),
            # Undeclared extra canonical area fails with an actionable Consumer roadmap hint.
            (
                "missing-consumer",
                "Completes `QuantumErrorCorrection/README.md` §3.1 for "
                "`TopologicalQuantumOrderAndSpectralStability/README.md` and `FiniteGroupLatticeAnyons/README.md`.\n\n"
                "Roadmap: QuantumErrorCorrection\n"
                "Consumer roadmap: TopologicalQuantumOrderAndSpectralStability\n"
                '<!--tauceti-target:v1 {"focus":"QuantumErrorCorrection","id":"stab"}-->\n',
                1,
            ),
            # Adding the missing Consumer roadmap line lets the PR pass.
            (
                "declared-consumer",
                "Completes `QuantumErrorCorrection/README.md` §3.1 for "
                "`TopologicalQuantumOrderAndSpectralStability/README.md` and `FiniteGroupLatticeAnyons/README.md`.\n\n"
                "Roadmap: QuantumErrorCorrection\n"
                "Consumer roadmap: TopologicalQuantumOrderAndSpectralStability\n"
                "Consumer roadmap: FiniteGroupLatticeAnyons\n"
                '<!--tauceti-target:v1 {"focus":"QuantumErrorCorrection","id":"stab"}-->\n',
                0,
            ),
            # Completed/ roadmaps are canonical areas too.
            (
                "completed-undeclared",
                "Extends `ArchivedArea/README.md`.\n\nRoadmap: PDE\n",
                1,
            ),
            (
                "completed-declared",
                "Extends `ArchivedArea/README.md`.\n\nRoadmap: PDE\nConsumer roadmap: ArchivedArea\n",
                0,
            ),
            # Invalid/conflicting/malformed Roadmap: lines and Roadmap: none with canonical citation fail.
            ("unknown-declared", "Roadmap: NotARoadmap\n", 1),
            ("conflicting-declared", "Roadmap: PDE\nRoadmap: ModelCategoryTheory\n", 1),
            ("malformed-declared", "Roadmap: PDE Extra\n", 1),
            ("none-with-citation", "Cites `PDE/README.md`.\n\nRoadmap: none\n", 1),
            # Fenced/quoted Roadmap: examples do not conflict.
            (
                "quoted-and-fenced",
                "Updates `PDE/README.md`.\n> Roadmap: QuotedExample\n```\nRoadmap: FencedExample\n```\nRoadmap: PDE\n",
                0,
            ),
        ]
        for name, body, expected_rc in cases:
            with self.subTest(case=name):
                label = rl.classify("feat: test", body, ["TauCeti/Test.lean"], areas)
                self.assertEqual(label != rl.UNKNOWN_LABEL, expected_rc == 0, (name, label))
                res = run_body(body)
                self.assertEqual(res.returncode, expected_rc, (name, res.stderr))
                if name == "missing-consumer":
                    self.assertIn("Consumer roadmap: FiniteGroupLatticeAnyons", res.stderr)

        # Without a roadmap checkout available, nested/capitalized paths never false-reject.
        self.assertEqual(run_body(cases[0][1], with_checkout=False).returncode, 0)
        self.assertEqual(run_body("Roadmap: PDE\nRoadmap: ModelCategoryTheory\n", with_checkout=False).returncode, 1)

    def test_the_markers_reach_the_wrapper_in_a_bubble_round(self):
        """The two-line TAUCETI_TARGET_MARKER through the Bubble command string: built by run_in_bubble's
        echo path, then sent the way Bubble sends `--command`, as one `bash -lc` string over ssh."""
        self.author()
        complete, partial = os.environ["TAUCETI_TARGET_MARKER"].splitlines()
        (self.tmp / "bin").mkdir()
        (self.tmp / "bin" / "gh").write_text("#!/bin/sh\nexit 0\n")
        (self.tmp / "bin" / "gh").chmod(0o755)
        script = REPO / "scripts" / "gh-safe-pr-create"
        inner = f'env PATH={self.tmp / "bin"}:"$PATH" {shlex.quote(str(script))} --body "$TCW_BODY"'
        cfg = SimpleNamespace(state=self.tmp / "state", home=self.tmp / "home", wid="w", logdir=self.tmp / "logs")
        out = io.StringIO()
        with (
            patch.dict(os.environ, TAUCETI_AGENT_ECHO="1"),
            patch.object(tc.agents, "ensure_bubble_home", lambda _cfg: dict(os.environ)),
            patch.object(tc.agents, "_bubble_pop", lambda _cfg, _env: None),
            contextlib.redirect_stdout(out),
        ):
            rc = tc.run_in_bubble(
                SimpleNamespace(cfg=cfg), tc.TAUCETI, "", SimpleNamespace(work_model="claude"), inner_cmd=inner
            )
        self.assertEqual(rc, 0)
        argv = shlex.split(out.getvalue().removeprefix("BUBBLE "))
        command = argv[argv.index("--command") + 1]
        self.assertIn("TAUCETI_TARGET_MARKER=", command)
        remote = shlex.join(["bash", "-lc", f"cd {shlex.quote(str(self.tmp))} && exec {command}"])
        env = {k: v for k, v in os.environ.items() if k != "TAUCETI_TARGET_MARKER"} | {"HOME": str(self.tmp)}
        verdicts = {
            body: subprocess.run(["bash", "-c", remote], env=env | {"TCW_BODY": body}, capture_output=True).returncode
            for body in (complete, partial, complete[: -len("}-->")])
        }
        self.assertEqual(list(verdicts.values()), [0, 0, 1])

    def test_a_round_that_also_maintains_forgejo_authors_from_the_list(self):
        self.w.cross_source_targets = [{"source": "forgejo", "pr": 5, "head": "a" * 40, "targets": []}]
        with patch.dict(os.environ, {"TAUCETI_WORKER_FORGES": "both", "TAUCETI_NEW_PR_FORGE": "github"}):
            prompt = self.author()
        self.assertIn("Your target is assigned: `kolmogorov-zero-one` in `MeasureTheory`", prompt)
        self.assertIn("source-targets.json", prompt)
        self.claims.begin_target_work.assert_called_once_with("MeasureTheory", "kolmogorov-zero-one")

    def test_open_pull_requests_on_the_other_forge_put_items_in_flight(self):
        from tauceti_worker.survey import work_target_keys

        self.path.write_text("<!-- tauceti-targets:v1 -->\n## Algebra\n- [ ] `first` — a\n- [ ] `second` — b\n")
        targets = work_target_keys(marker("Algebra", "first"))
        self.w.cross_source_targets = [{"source": "forgejo", "pr": 5, "head": "a" * 40, "targets": targets}]
        for _ in range(2):
            self.assertIn("Your target is assigned: `second` in `Algebra`", self.author())
        self.assertIn("  - [~] `first` — a", self.prompts[-1])
        self.claims.begin_target_work.assert_called_with("Algebra", "second")
        self.assertEqual(t.inventory_keys([{"targets": [*targets, "junk", '["x"]']}, {}]), {("Algebra", "first")})

    def test_live_statuses_reach_the_prompt(self):
        self.w.gh = github(merged=[(7, marker("Probability", "truncation-bounds"))])
        prompt = self.author("Probability")
        self.assertIn("- [x] `truncation-bounds`", prompt)
        self.assertIn("needs: `borel-cantelli` [x], `truncation-bounds` [x])", prompt)

    def test_claims_held_elsewhere_are_passed_over(self):
        self.path.write_text(
            "<!-- tauceti-targets:v1 -->\n## Algebra\n" + "".join(f"- [ ] `s{i}` — item\n" for i in range(12))
        )
        self.claims.begin_target_work.side_effect = [1, 1, 0]
        self.assertIn("Your target is assigned: `s2` in `Algebra`", self.author())
        # A claim error defers authoring rather than starting an unclaimed agent.
        self.claims.begin_target_work.side_effect = [1, 2]
        prompts = len(self.prompts)
        with self.assertRaisesRegex(tc.GitHubUnavailable, "claim namespace .* unavailable"):
            self.author()
        self.assertEqual(len(self.prompts), prompts)
        # Past the bounded wait, authoring proceeds unclaimed on the item whose claim failed.
        self.claims.begin_target_work.side_effect = [1, 2]
        with patch.dict(os.environ, {"TAUCETI_CLAIM_UNREACHABLE_WAIT_S": "0"}):
            self.assertIn("Your target is assigned: `s1` in `Algebra`", self.author())
        self.claims.begin_target_work.side_effect = None
        self.claims.begin_target_work.reset_mock(return_value=True)
        self.claims.begin_target_work.return_value = 1
        with self.assertRaisesRegex(tc.NoProgress, r"none of the 8 eligible target\(s\) of targets.md tried") as scan:
            self.author()
        self.assertNotIsInstance(scan.exception, tc.NoEligibleTarget)
        self.assertIsInstance(scan.exception, tc.TargetsPassedOver)
        self.assertEqual(self.claims.begin_target_work.call_count, work.MAX_TARGET_TRIES)

    def ten_items_the_first_eight_held(self):
        """Ten eligible items in one area, the first eight held by other workers throughout."""
        self.path.write_text(
            "<!-- tauceti-targets:v1 -->\n## Algebra\n" + "".join(f"- [ ] `s{i}` — item\n" for i in range(10))
        )
        held = {f"s{i}" for i in range(8)}
        self.claims.begin_target_work.side_effect = lambda area, slug: 1 if slug in held else 0

    def tried(self):
        calls = self.claims.begin_target_work.call_args_list
        self.claims.begin_target_work.reset_mock()
        return [c.args[1] for c in calls]

    def test_the_items_past_the_eighth_get_a_turn(self):
        self.ten_items_the_first_eight_held()
        with self.assertRaisesRegex(tc.TargetsPassedOver, r"none of the 8 .* the next round starts at Algebra/s8"):
            self.author("Algebra")
        self.assertEqual(self.tried(), [f"s{i}" for i in range(8)])
        self.assertIn("Your target is assigned: `s8` in `Algebra`", self.author("Algebra"))
        self.assertEqual(self.tried(), ["s8"])
        # The next round carries on from there rather than spend its tries on the head again.
        self.w.gh = github(open_bodies=[marker("Algebra", "s8")])
        self.assertIn("Your target is assigned: `s9` in `Algebra`", self.author("Algebra"))
        self.assertEqual(self.tried(), ["s9"])
        # Past the last candidate it is back at the head, and a round that tries them all leaves no record.
        self.w.gh = github(open_bodies=[marker("Algebra", "s8"), marker("Algebra", "s9")])
        with self.assertRaisesRegex(
            tc.TargetsPassedOver, r"none of the 8 eligible target\(s\) .*\(8 eligible; [^;]*\)$"
        ):
            self.author("Algebra")
        self.assertEqual(self.tried(), [f"s{i}" for i in range(8)])
        self.assertFalse((self.tmp / work.TARGET_SCAN).exists())

    def test_a_round_that_takes_an_item_from_the_head_leaves_no_record(self):
        self.ten_items_the_first_eight_held()
        with self.assertRaises(tc.TargetsPassedOver):
            self.author("Algebra")
        self.claims.begin_target_work.side_effect = None
        self.claims.begin_target_work.return_value = 0
        self.path.write_text(self.path.read_text().replace("`s8`", "`t8`"))  # the recorded item has left the list
        self.assertIn("Your target is assigned: `s0` in `Algebra`", self.author("Algebra"))
        self.assertFalse((self.tmp / work.TARGET_SCAN).exists())
        self.assertIn("Your target is assigned: `s0` in `Algebra`", self.author("Algebra"))
        # A record left by another list does not move this one's start.
        (self.tmp / work.TARGET_SCAN).write_text(json.dumps({"list": "/elsewhere.md", "area": "Algebra", "slug": "s5"}))
        self.assertIn("Your target is assigned: `s0` in `Algebra`", self.author("Algebra"))

    def test_an_item_that_landed_long_ago_is_not_assigned_again(self):
        self.path.write_text("<!-- tauceti-targets:v1 -->\n## Algebra\n- [ ] `old` — item\n- [ ] `new` — item\n")
        self.w.gh = github(older=[(41, marker("Algebra", "old")), (42, marker("Algebra", "new", partial=True))])
        with patch.object(work, "log") as log:
            self.assertIn("Your target is assigned: `new` in `Algebra`", self.author())
        self.assertIn("target Algebra/old landed in #41; mark it `[x]` in targets.md", log.call_args_list[0].args[0])
        self.claims.begin_target_work.assert_called_once_with("Algebra", "new")

    def test_nothing_is_authored_without_an_eligible_item_or_a_live_view(self):
        with self.assertRaisesRegex(tc.NoEligibleTarget, "offers nothing to author in Probability"):
            self.author("Probability")

        def unreadable():
            raise tc.GitHubError("HTTP 504")

        self.w.gh.open_prs = unreadable
        with self.assertRaisesRegex(tc.NoProgress, "cannot read pull requests for the target list") as read:
            self.author()
        self.assertNotIsInstance(read.exception, tc.NoEligibleTarget)
        self.assertEqual(self.prompts, [])
        self.claims.begin_target_work.assert_not_called()

    def test_without_a_list_the_prompt_is_unchanged(self):
        os.environ["TAUCETI_ROADMAP_TARGETS"] = ""
        prompt = self.author("Topology")
        self.assertIn("## Choose a target\n- **Choose a concrete target.** Start with `Topology`", prompt)
        self.assertNotIn("__TARGET_LIST__", prompt)
        self.claims.begin_target_work.assert_not_called()

    def test_the_list_chooses_the_area_of_an_unpinned_round(self):
        opts = work.RoundOpts(only=["roadmap"], agent="claude", work_model="claude", sandbox_host=True, dry_run=False)
        cfg = SimpleNamespace(wid="worker3", sbcache=self.tmp / "sb", store_dir=self.tmp / "review", state=self.tmp)
        w = SimpleNamespace(
            cfg=cfg, gh=SimpleNamespace(repo="org/repo"), claims=SimpleNamespace(), rs=None, counters=None
        )
        seen = []
        with (
            patch.dict(os.environ, {"TAUCETI_GITHUB_STATE_URL": "https://state.test"}),
            patch.object(work, "roadmap_only", return_value=None),
            patch.object(work, "mirror_creds"),
            patch("tauceti_worker.survey.me", return_value="science"),
            patch("tauceti_worker.github_state.read_survey", return_value=(True, SurveyRows([], {"science": 0}))),
            patch("tauceti_worker.fleet_capacity.roadmap_focus", return_value=["Topology"]) as focus,
            patch.object(work, "roadmap_areas", return_value=["Topology"]),
            patch.object(
                work, "dispatch", side_effect=lambda stage, _w, _sv, c, _o: seen.append((stage, c.reason)) or 0
            ),
        ):
            work.run_round(w, opts)
            focus.assert_not_called()
            os.environ["TAUCETI_ROADMAP_TARGETS"] = ""
            work.run_round(w, opts)
        self.assertEqual(seen, [("roadmap", "auto"), ("roadmap", "Topology")])


class Forgejo(unittest.TestCase):
    """A list on a Forgejo source, built the way upstream's Forgejo tests build one: a real
    ForgejoWorkerSource over a mocked native API."""

    def setUp(self):
        from tauceti_tools.ci_candidate import RepositoryIdentity
        from tauceti_tools.forge import Forge, RepositoryRef

        from tauceti_worker.forgejo_worker import ForgejoWorkerSource

        self.repo = RepositoryRef(Forge("forgejo", "https://git.example.org"), "one/project")
        self.api = Mock(forge=self.repo.forge, _token="fixture-token", max_bytes=1024 * 1024, max_pages=100)
        self.source = ForgejoWorkerSource(RepositoryIdentity(self.repo, 7), self.api, token_file=None)
        self.closed = []  # the closed-pull listing's pages; `found` is the keyword search's
        self.found = []
        self.api.pages.side_effect = lambda path, **_options: iter(self.closed if "/pulls?" in path else self.found)
        self.api.pull.side_effect = lambda _repository, number: {"number": number, "base": {"ref": "main"}}
        self.source.open_prs = Mock(return_value=[])

    @staticmethod
    def pull(number, body, merged=True, base="main"):
        return {
            "number": number,
            "title": "t",
            "body": body,
            "state": "closed",
            "merged": merged,
            "base": {"ref": base},
        }

    def test_merged_listing_and_keyword_search(self):
        self.closed = [
            [self.pull(1, "none"), self.pull(2, "none"), self.pull(3, marker("Algebra", "a"), merged=False)],
            [self.pull(4, marker("Algebra", "a")), self.pull(5, marker("Algebra", "b"))],
        ]
        recent = self.source.merged_prs(f"{t.MERGED_SEARCH} sort:updated-desc", limit=1)
        self.assertEqual([(d["number"], d["url"]) for d in recent], [(4, self.repo.pull_url(4))])
        self.assertEqual(self.api.pages.call_args.args[0], "repos/one/project/pulls?state=closed&stat=false")
        self.assertEqual(self.api.pages.call_args.kwargs, {"page_size": 20}, "closed pull listings read short pages")
        self.api.max_pages = 1
        self.assertEqual(self.source.merged_prs(f"{t.MERGED_SEARCH} sort:created", limit=200), [])
        self.api.max_pages = 100
        item = t.TargetItem("Algebra", "a", "open", "x")
        landed = t.target_markers(item)[0]
        self.found = [
            [
                {"number": 8, "body": landed, "pull_request": {"merged": True}},
                {"number": 9, "body": landed, "pull_request": {"merged": False}},
                {"number": 10, "body": marker("Algebra", "ab"), "pull_request": {"merged": True}},
            ]
        ]
        self.assertEqual(t.landed_pr(item, self.source), 8)
        path = self.api.pages.call_args.args[0]
        self.assertTrue(path.startswith("repos/one/project/issues?type=pulls&state=closed&q="), path)
        from tauceti_tools.forge import ForgeError

        from tauceti_worker.config import SourceUnavailable

        self.api.pages.side_effect = ForgeError("down")
        with self.assertRaises(SourceUnavailable):
            self.source.merged_prs(f"{t.MERGED_SEARCH} sort:updated", limit=200)

    def test_a_queue_landed_pull_request_completes_its_item(self):
        """The merge queue lands a pull request by squash and closes it, unmerged, under the Bors title."""
        from tauceti_worker.github import BORS_MERGED_PREFIX

        title = BORS_MERGED_PREFIX + "Prove a"
        landed = dict(self.pull(6, marker("Algebra", "a"), merged=False), title=title)
        unmerged = dict(self.pull(7, marker("Algebra", "b"), merged=False), title="Prove b")
        self.closed = [[landed, unmerged]]
        listed = t.parse_targets("<!-- tauceti-targets:v1 -->\n## Algebra\n- [ ] `a` — x\n- [ ] `b` — y\n")
        with patch.object(self.source, "target_queue_landed", return_value=False) as proof:
            self.assertEqual(status(t.live_targets(listed, self.source)), {"a": "open", "b": "open"})
            proof.assert_called_once_with(6, "main")
            proof.return_value = True
            self.source.cache.invalidate()
            self.assertEqual(status(t.live_targets(listed, self.source)), {"a": "done", "b": "open"})
            self.found = [[{"number": 6, "title": title, "body": landed["body"], "state": "closed"}]]
            self.assertEqual(t.landed_pr(listed.find("a"), self.source), 6)

    def test_partial_clause_names_a_forgejo_pull_request_by_url(self):
        url = self.repo.pull_url(5)
        listed = t.parse_targets(f"<!-- tauceti-targets:v1 -->\n## Algebra\n- [ ] `a` — x (partial: #5, {url})\n")
        item = listed.find("a")
        self.assertEqual(t.landed([item], [{"number": 5, "body": marker("Algebra", "a"), "url": url}]), {})
        self.assertEqual(t.landed([item], [{"number": 5, "body": marker("Algebra", "a")}]), {})
        other = {
            "number": 5,
            "body": marker("Algebra", "a"),
            "url": self.repo.pull_url(6).replace("/6", "/5x"),
            "baseRefName": "main",
        }
        self.assertEqual(t.landed([item], [other]), {("Algebra", "a"): 5})

    def test_author_claims_stay_in_the_shared_github_namespace(self):
        from tauceti_worker.source_claims import SourceClaims

        entered = []

        @contextlib.contextmanager
        def shared():
            entered.append(True)
            yield

        cleanups = []
        claims = SourceClaims(
            SimpleNamespace(wid="w1", state=Path(tempfile.mkdtemp())),
            SimpleNamespace(add_cleanup=cleanups.append),
            self.source,
        )
        with (
            patch("tauceti_worker.worker_sources.shared_github_environment", shared),
            patch("tauceti_worker.round.claims_repo", return_value="org/claims"),
            patch("tauceti_worker.round.subprocess.run", return_value=SimpleNamespace(returncode=0)) as run,
            patch.object(SourceClaims, "start_heartbeat"),
            patch.object(SourceClaims, "stop_heartbeat"),
        ):
            self.assertEqual(claims.begin_target_work("Algebra", "a"), 0)
            for cleanup in cleanups:
                cleanup()
        self.assertEqual(
            [c.args[0][1:3] for c in run.call_args_list],
            [["acquire", "author/Algebra/a"], ["release", "author/Algebra/a"]],
        )
        self.assertEqual(len(entered), 2)
        self.assertIsNone(claims.held)


class ForgejoIdentity(unittest.TestCase):
    """Fork resolution beside author claims, partial-URL identity, spaced marker JSON, and claim
    cleanup after a branch collision, on the `Forgejo` fixture."""

    setUp = Forgejo.setUp
    pull = staticmethod(Forgejo.pull)

    def test_the_github_claim_fork_does_not_become_the_native_fork(self):
        github = importlib.import_module("tauceti_worker.github")
        sources = importlib.import_module("tauceti_worker.worker_sources")
        self.source.writable_repository = Mock(return_value=SimpleNamespace(name="native-user/project"))
        github.ensure_fork.cache_clear()
        self.addCleanup(github.ensure_fork.cache_clear)
        with (
            patch.object(github, "_resolve_fork", return_value="github-user/TauCeti"),
            patch.object(github, "can_push", return_value=True),
        ):
            self.assertEqual(github.ensure_fork(), "github-user/TauCeti")
            token = sources._selected.set(self.source)
            try:
                self.assertEqual(github.ensure_fork(), "native-user/project")
                self.assertEqual(github.ensure_fork(), "native-user/project")
            finally:
                sources._selected.reset(token)
            self.assertEqual(github.ensure_fork(), "github-user/TauCeti")
        self.source.writable_repository.assert_called_once_with()

    def test_a_partial_url_matches_whatever_its_case(self):
        for url in ("https://git.example.org/One/Project/pulls/5", "HTTPS://GIT.EXAMPLE.ORG/ONE/PROJECT/pulls/5"):
            listed = t.parse_targets(
                f"<!-- tauceti-targets:v1 -->\n## Algebra\n- [ ] `a` — x (partial: {url})\n- [ ] `b` — y (needs: a)\n"
            )
            self.closed = [[self.pull(5, marker("Algebra", "a"))]]
            live = t.live_targets(listed, self.source)
            self.assertEqual(status(live), {"a": "open", "b": "open"}, url)
            self.assertEqual([it.slug for it in t.eligible_items(live, "Algebra")], ["a"])

    def test_spaced_marker_json_still_counts_as_a_landing(self):
        spaced = '<!--tauceti-target:v1 {"focus": "Algebra", "id": "old"}-->'
        self.found = [[{"number": 8, "body": spaced, "pull_request": {"merged": True}}]]
        self.assertEqual(t.landed_pr(t.TargetItem("Algebra", "old", "open", "x"), self.source), 8)
        self.assertIn("q=old", self.api.pages.call_args.args[0])

    def test_an_author_claim_is_released_after_a_branch_collision(self):
        from tauceti_worker.source_claims import SourceClaims

        cleanups = []
        claims = SourceClaims(
            SimpleNamespace(wid="w1", state=Path(tempfile.mkdtemp())),
            SimpleNamespace(add_cleanup=cleanups.append),
            self.source,
        )
        stale = Mock()
        claims.lease = stale  # what begin_branch_work leaves behind when another worker holds the branch
        with (
            patch("tauceti_worker.worker_sources.shared_github_environment", contextlib.nullcontext),
            patch("tauceti_worker.round.claims_repo", return_value="org/claims"),
            patch("tauceti_worker.round.subprocess.run", return_value=SimpleNamespace(returncode=0)) as run,
            patch.object(SourceClaims, "start_heartbeat"),
            patch.object(SourceClaims, "stop_heartbeat"),
        ):
            self.assertEqual(claims.begin_target_work("Algebra", "next"), 0)
            for cleanup in cleanups:
                cleanup()
        self.assertEqual(
            [c.args[0][1:3] for c in run.call_args_list],
            [["acquire", "author/Algebra/next"], ["release", "author/Algebra/next"]],
        )
        stale.release.assert_not_called()
        self.assertIsNone(claims.lease)


class OpenBeyondListing(unittest.TestCase):
    def test_an_older_open_pull_request_on_another_base_stays_in_flight(self):
        """Completion searches are restricted to the base branch; the open search is not."""
        item = t.TargetItem("Algebra", "old", "open", "x")
        open_elsewhere = {"number": 41, "body": marker("Algebra", "old"), "state": "OPEN", "baseRefName": "integration"}

        def answer(limit, search=""):
            if not search:
                return GitHubHistoryLookup.NEWER
            return [] if "base:main" in search.split() else [open_elsewhere]

        gh = SimpleNamespace(target_marker_prs=Mock(side_effect=answer))
        reads = t.GitHubMarkerReads(gh)
        with patch("tauceti_worker.worker_sources.shared_github_environment", contextlib.nullcontext):
            self.assertIsNone(t.landed_pr(item, reads))
            self.assertEqual(t.open_pr(item, reads), 41)


class ClaimsBeforeAuthoring(unittest.TestCase):
    """A round whose repair claimed a branch and then fell through to list authoring."""

    def test_a_held_github_branch_claim_is_released_first(self):
        cleanups = []
        claims = tc.Claims(
            SimpleNamespace(wid="w1", state=Path(tempfile.mkdtemp())), SimpleNamespace(add_cleanup=cleanups.append)
        )
        claims.held = ("branch/5", "org/claims")
        with (
            patch("tauceti_worker.round.claims_repo", return_value="org/claims"),
            patch("tauceti_worker.round.subprocess.run", return_value=SimpleNamespace(returncode=0)) as run,
            patch.object(tc.Claims, "start_heartbeat"),
            patch.object(tc.Claims, "stop_heartbeat"),
        ):
            self.assertEqual(claims.begin_target_work("Algebra", "a"), 0)
            for cleanup in cleanups:
                cleanup()
        self.assertEqual(
            [c.args[0][1:3] for c in run.call_args_list],
            [["release", "branch/5"], ["acquire", "author/Algebra/a"], ["release", "author/Algebra/a"]],
        )

    def test_the_branch_heartbeat_stops_before_the_author_claim(self):
        """Even when releasing the branch claim fails, its renewer must not outlive the handoff."""
        claims = tc.Claims(
            SimpleNamespace(wid="w1", state=Path(tempfile.mkdtemp())), SimpleNamespace(add_cleanup=lambda _f: None)
        )
        renewer = Mock()
        read_end, write_end = os.pipe()
        self.addCleanup(os.close, read_end)
        claims.held, claims._hb, claims._hb_wfd = ("branch/5", "org/claims"), renewer, write_end
        verdicts = {"release": 2, "acquire": 0}
        with (
            patch("tauceti_worker.round.claims_repo", return_value="org/claims"),
            patch(
                "tauceti_worker.round.subprocess.run",
                side_effect=lambda argv, **_k: SimpleNamespace(returncode=verdicts[argv[1]]),
            ),
            patch.object(tc.Claims, "start_heartbeat"),
        ):
            self.assertEqual(claims.begin_target_work("Algebra", "a"), 0)
        renewer.terminate.assert_called_once_with()
        self.assertEqual(os.read(read_end, 1), b"")  # the renewer's pipe is closed: it sees EOF

    def test_a_held_native_branch_lease_is_released_first(self):
        from tauceti_worker.source_claims import SourceClaims

        fixture = Forgejo()
        fixture.setUp()
        cleanups = []
        claims = SourceClaims(
            SimpleNamespace(wid="w1", state=Path(tempfile.mkdtemp())),
            SimpleNamespace(add_cleanup=cleanups.append),
            fixture.source,
        )
        acquired = Mock()
        claims.lease, claims.held = acquired, ("branch/5", "forgejo-key")
        with (
            patch("tauceti_worker.worker_sources.shared_github_environment", contextlib.nullcontext),
            patch("tauceti_worker.round.claims_repo", return_value="org/claims"),
            patch("tauceti_worker.round.subprocess.run", return_value=SimpleNamespace(returncode=0)) as run,
            patch.object(SourceClaims, "start_heartbeat"),
            patch.object(SourceClaims, "stop_heartbeat"),
        ):
            self.assertEqual(claims.begin_target_work("Algebra", "a"), 0)
            for cleanup in cleanups:
                cleanup()
        acquired.release.assert_called_once_with()
        self.assertEqual(
            [c.args[0][1:3] for c in run.call_args_list],
            [["acquire", "author/Algebra/a"], ["release", "author/Algebra/a"]],
        )
        self.assertIsNone(claims.lease)
        self.assertIsNone(claims.held)


class GitHubHistoryLookup(unittest.TestCase):
    NEWER = [
        {"number": 500 + i, "body": marker("Algebra", f"x{i}"), "state": "MERGED", "baseRefName": "main"}
        for i in range(200)
    ]

    def reads(self, listing, found=()):
        """A GitHubMarkerReads over `listing`, whose per-item search finds `found`."""
        self.gh = SimpleNamespace(
            target_marker_prs=Mock(side_effect=lambda limit, search="": list(found) if search else listing)
        )
        return t.GitHubMarkerReads(self.gh)

    def landed(self, reads, item):
        with patch("tauceti_worker.worker_sources.shared_github_environment", contextlib.nullcontext):
            return t.landed_pr(item, reads)

    def test_a_full_snapshot_falls_back_to_the_per_item_search(self):
        old = t.TargetItem("Algebra", "old", "open", "x")
        reads = self.reads(
            self.NEWER, [{"number": 1, "body": marker("Algebra", "old"), "state": "MERGED", "baseRefName": "main"}]
        )
        self.assertEqual(self.landed(reads, old), 1)
        self.assertEqual(self.landed(reads, t.TargetItem("Algebra", "x3", "open", "x")), 503)
        searches = [c.kwargs.get("search", "") for c in self.gh.target_marker_prs.call_args_list]
        self.assertEqual(len(searches), 2)
        self.assertIn('"id":"old"', searches[1].replace("\\", ""))
        self.assertIsNone(
            self.landed(
                self.reads(self.NEWER[:5], [{"number": 1, "body": "", "state": "MERGED", "baseRefName": "main"}]), old
            )
        )
        self.assertEqual(len(self.gh.target_marker_prs.call_args_list), 1)

    def test_a_snapshot_match_that_does_not_complete_the_item_still_falls_back(self):
        full = {"number": 300, "body": marker("Algebra", "old"), "state": "MERGED", "baseRefName": "main"}
        partial = {
            "number": 1,
            "body": marker("Algebra", "old", partial=True),
            "state": "MERGED",
            "baseRefName": "main",
        }
        old = t.TargetItem("Algebra", "old", "open", "x")
        self.assertEqual(self.landed(self.reads([partial, *self.NEWER[:199]], [partial, full]), old), 300)
        named = {"number": 1, "body": marker("Algebra", "old"), "state": "MERGED", "baseRefName": "main"}
        excused = t.TargetItem("Algebra", "old", "open", "x", meta=("partial: #1",))
        self.assertEqual(self.landed(self.reads([named, *self.NEWER[:199]], [named, full]), excused), 300)

    def test_an_open_pull_request_beyond_the_snapshot_is_in_flight(self):
        old = t.TargetItem("Algebra", "old", "open", "x")
        reads = self.reads(self.NEWER, [{"number": 2, "body": marker("Algebra", "old"), "state": "OPEN"}])
        with patch("tauceti_worker.worker_sources.shared_github_environment", contextlib.nullcontext):
            self.assertIsNone(t.landed_pr(old, reads))
            self.assertEqual(t.open_pr(old, reads), 2)
            self.assertIsNone(t.open_pr(old, self.reads(self.NEWER[:5], [{"number": 2, "state": "OPEN"}])))
        self.assertEqual(len(self.gh.target_marker_prs.call_args_list), 1)


class ForgejoRound(unittest.TestCase):
    """A roadmap round whose new pull requests go to Forgejo, alone and beside GitHub."""

    author = Round.author

    def setUp(self):
        Round.setUp(self)
        self.fixture = fixture = Forgejo()
        fixture.setUp()
        self.forgejo, self.api = fixture.source, fixture.api
        self.w.gh = self.forgejo
        self.path.write_text(
            "<!-- tauceti-targets:v1 -->\n## Algebra\n- [ ] `first` — a\n- [ ] `second` — b (needs: `first`)\n"
            "- [ ] `third` — c\n"
        )
        self.github_rows = []
        self.github_found = []  # what a per-item GitHub search finds
        self.github_reads = Mock(side_effect=lambda limit: self.github_rows)
        for item in (
            patch("tauceti_worker.worker_sources.current", return_value=self.forgejo),
            patch("tauceti_worker.worker_sources.shared_github_environment", contextlib.nullcontext),
            patch(
                "tauceti_worker.github.GitHub.target_marker_prs",
                lambda _gh, *, limit, search="": self.github_found if search else self.github_reads(limit),
            ),
        ):
            item.start()
            self.addCleanup(item.stop)

    def test_a_forgejo_landing_unlocks_its_dependents(self):
        self.fixture.closed = [[Forgejo.pull(12, marker("Algebra", "first"))]]
        prompt = self.author()
        self.assertIn("Your target is assigned: `second` in `Algebra`", prompt)
        self.assertIn("  - [x] `first` — a", prompt)
        self.claims.begin_target_work.assert_called_once_with("Algebra", "second")
        complete, partial = os.environ["TAUCETI_TARGET_MARKER"].splitlines()
        self.assertEqual(complete, '<!--tauceti-target:v1 {"focus":"Algebra","id":"second"}-->')

    def test_an_open_forgejo_pull_request_puts_its_item_in_flight(self):
        self.forgejo.open_prs.return_value = [{"number": 4, "body": marker("Algebra", "first")}]
        self.assertIn("Your target is assigned: `third` in `Algebra`", self.author())

    def test_a_mixed_round_reads_both_forges(self):
        self.w.target_sources = [github(merged=[(7, marker("Algebra", "third"))])]
        self.forgejo.open_prs.return_value = [{"number": 4, "body": marker("Algebra", "first")}]
        with self.assertRaisesRegex(tc.NoProgress, "wait on needs"):
            self.author()
        self.w.target_sources = [github(open_bodies=[marker("Algebra", "third")])]
        self.forgejo.open_prs.return_value = []
        self.assertIn("Your target is assigned: `first` in `Algebra`", self.author())

    def test_a_forgejo_only_round_reads_the_lists_github_history_in_one_request(self):
        self.github_rows = [
            {"number": 30, "title": "t", "body": marker("Algebra", "first"), "state": "MERGED", "baseRefName": "main"},
            {"number": 31, "title": "t", "body": marker("Algebra", "third"), "state": "OPEN"},
        ]
        prompt = self.author()
        self.assertIn("Your target is assigned: `second` in `Algebra`", prompt)
        self.assertIn("  - [x] `first` — a", prompt)
        self.assertIn("  - [~] `third` — c", prompt)
        self.github_reads.assert_called_once_with(200)
        closed = {"number": 32, "title": "t", "body": "", "state": "CLOSED", "headRefOid": "c" * 40}
        listed = subprocess.CompletedProcess([], 0, json.dumps([closed]), "")
        with (
            patch("tauceti_worker.github_transport.shared_read", lambda _key, fetch, ttl: fetch()),
            patch.object(tc.GitHub, "_gh", return_value=listed) as gh,
        ):
            rows = TARGET_MARKER_PRS(tc.GitHub(), limit=200)
        self.assertIn("number,title,body,state,headRefOid,baseRefName", gh.call_args.args[0])
        self.assertEqual(rows[0]["headRefOid"], "c" * 40)
        self.github_rows = [closed]
        self.assertEqual(t.GitHubMarkerReads()._listing()[0]["headRefOid"], "c" * 40)

    def test_an_older_open_github_pull_request_is_not_assigned_again(self):
        self.github_rows = GitHubHistoryLookup.NEWER
        self.github_found = [{"number": 2, "title": "t", "body": marker("Algebra", "first"), "state": "OPEN"}]
        with patch.object(work, "log") as log:
            self.assertIn("Your target is assigned: `third` in `Algebra`", self.author())
        self.assertTrue(any("Algebra/first is open in #2" in c.args[0] for c in log.call_args_list))

    def test_a_github_item_in_flight_is_not_assigned_again(self):
        self.github_rows = [{"number": 31, "title": "t", "body": marker("Algebra", "first"), "state": "OPEN"}]
        self.assertIn("Your target is assigned: `third` in `Algebra`", self.author())

    def test_unreadable_github_leaves_the_lists_own_marks(self):
        self.github_reads.side_effect = tc.GitHubError("rate limited")
        with patch.object(t, "log") as log:
            self.assertIn("Your target is assigned: `first` in `Algebra`", self.author())
        self.assertIn("GitHub pull requests unreadable (rate limited)", log.call_args_list[0].args[0])

    def test_the_github_read_can_be_turned_off(self):
        self.github_rows = [{"number": 31, "title": "t", "body": marker("Algebra", "first"), "state": "OPEN"}]
        with patch.dict(os.environ, {"TAUCETI_ROADMAP_TARGETS_GITHUB": "0"}):
            self.assertIn("Your target is assigned: `first` in `Algebra`", self.author())
        self.github_reads.assert_not_called()

    def test_a_remembered_github_landing_counts_only_in_a_round_that_reads_github(self):
        from tauceti_worker.constants import TAUCETI

        self.api.max_pages = 1  # the Forgejo listing is incomplete, so `first` is searched there as well
        self.fixture.closed = [[Forgejo.pull(40, marker("Algebra", "elsewhere"))]]
        self.github_rows = GitHubHistoryLookup.NEWER
        self.github_found = [
            {"number": 2, "title": "t", "body": marker("Algebra", "first"), "state": "MERGED", "baseRefName": "main"}
        ]
        record = self.tmp / t.PREREQUISITES_FILE
        with patch.object(t, "log"):
            self.assertIn("Your target is assigned: `second` in `Algebra`", self.author())
            landed = json.loads(record.read_text())["landed"]["Algebra/first"]
            self.assertEqual((landed["pr"], landed["source"]), (2, f"github:{TAUCETI.casefold()}"))
            self.github_found = []  # from here on only the record knows of #2
            with patch.dict(os.environ, {"TAUCETI_ROADMAP_TARGETS_GITHUB": "0"}):
                prompt = self.author()
            self.assertIn("Your target is assigned: `first` in `Algebra`", prompt)
            self.assertIn("  - [ ] `second` — b (needs: `first` [ ])", prompt)
            self.assertIn("Algebra/first", json.loads(record.read_text())["landed"])
            self.assertIn("Your target is assigned: `second` in `Algebra`", self.author())

    def test_the_common_dispatch_takes_a_roadmap_round_on_forgejo(self):
        """dispatch → _still_actionable → the Forgejo adapter's candidate authorization → do_roadmap.
        A roadmap candidate has no pull request, so there is nothing for the adapter to authorize."""
        self.forgejo.validate_binding = Mock()
        self.forgejo.pr_list = Mock(return_value=[])  # the progress guard's open-PR snapshot
        opts = work.RoundOpts(only=["roadmap"], agent="claude", work_model="claude", sandbox_host=True, dry_run=False)
        with (
            patch.object(work.shutil, "which", return_value="/usr/bin/claude"),
            patch.object(work, "_check_stage_read_quota"),
            patch("tauceti_worker.activity.select"),
        ):
            # The stub agent opens no pull request, so the progress guard ends the round afterwards.
            with self.assertRaisesRegex(tc.NoProgress, "nothing landed"):
                work.dispatch("roadmap", self.w, tc.Survey(worker_id="w"), tc.Candidate(0, "", "auto"), opts)
        self.assertIn("Your target is assigned: `first` in `Algebra`", self.prompts[-1])

    def test_no_progress_temporarily_skips_the_assigned_target(self):
        self.forgejo.validate_binding = Mock()
        self.forgejo.pr_list = Mock(return_value=[])
        opts = work.RoundOpts(only=["roadmap"], agent="claude", work_model="claude", sandbox_host=True, dry_run=False)
        clock = Mock(return_value=1000)

        def author():
            with self.assertRaisesRegex(tc.NoProgress, "nothing landed"):
                work.dispatch("roadmap", self.w, tc.Survey(worker_id="w"), tc.Candidate(0, "", "auto"), opts)

        with (
            patch.object(work.shutil, "which", return_value="/usr/bin/claude"),
            patch.object(work, "_check_stage_read_quota"),
            patch.object(work.time, "time", clock),
            patch("tauceti_worker.activity.select"),
        ):
            author()
            self.assertIn("Your target is assigned: `first` in `Algebra`", self.prompts[-1])
            clock.return_value += 1
            author()
            self.assertIn("Your target is assigned: `third` in `Algebra`", self.prompts[-1])
            with self.assertRaisesRegex(tc.TargetsPassedOver, "cooling down"):
                work.dispatch("roadmap", self.w, tc.Survey(worker_id="w"), tc.Candidate(0, "", "auto"), opts)
            self.assertEqual(len(self.prompts), 2)
            clock.return_value = 1000 + work.TARGET_COOLDOWN_S
            author()
            self.assertIn("Your target is assigned: `first` in `Algebra`", self.prompts[-1])

    def test_an_unavailable_forgejo_listing_authors_nothing(self):
        self.forgejo.open_prs.return_value = None
        with self.assertRaisesRegex(tc.NoProgress, "cannot read pull requests for the target list"):
            self.author()
        self.claims.begin_target_work.assert_not_called()


class OpenFallback(unittest.TestCase):
    """--roadmap-targets-fallback: a round the list offers nothing authors as a worker without one."""

    author = Round.author

    def setUp(self):
        Round.setUp(self)
        os.environ["TAUCETI_ROADMAP_TARGETS_FALLBACK"] = "1"
        os.environ["TAUCETI_TARGET_MARKER"] = marker("Probability", "stale")

    def assert_open_work(self, prompt, area):
        self.assertIn(f"## Choose a target\n- **Choose a concrete target.** Start with `{area}`", prompt)
        self.assertNotIn("Your target is assigned", prompt)
        self.assertNotIn("TAUCETI_TARGET_MARKER", os.environ)
        state = json.loads(self.status.read_text())
        self.assertIsNone(state["roadmap_target"])
        self.assertTrue(state["target"].startswith("new PR (open work: "), state)

    def test_off_by_default(self):
        os.environ.pop("TAUCETI_ROADMAP_TARGETS_FALLBACK")
        self.assertFalse(tc.roadmap_targets_fallback())
        with self.assertRaisesRegex(tc.NoEligibleTarget, "offers nothing to author in Probability"):
            self.author("Probability")
        self.assertEqual(self.prompts, [])

    def test_an_offered_item_is_still_targeted(self):
        prompt = self.author()
        self.assertIn("Your target is assigned: `kolmogorov-zero-one` in `MeasureTheory`", prompt)
        self.claims.begin_target_work.assert_called_once_with("MeasureTheory", "kolmogorov-zero-one")
        self.assertIn('"id":"kolmogorov-zero-one"', os.environ["TAUCETI_TARGET_MARKER"])

    def test_a_round_the_list_offers_nothing_authors_open_work(self):
        with patch.object(work, "log") as log:
            prompt = self.author("Probability")
        self.assert_open_work(prompt, "Probability")
        self.assertIn(
            "→ ROADMAP open work (--roadmap-targets-fallback): the target list offers nothing to author in "
            "Probability (1 open item(s) wait on needs that have not landed)",
            [c.args[0] for c in log.call_args_list],
        )
        self.claims.begin_target_work.assert_not_called()

    def test_open_work_gets_the_claim_namespace_an_assigned_item_does_not(self):
        seen = []

        def agent(cwd, prompt, *a, **k):
            self.prompts.append(prompt)
            seen.append(os.environ.get("CLAIM_REPO"))
            return 0

        with patch.dict(os.environ), patch.object(work, "run_agent_host", side_effect=agent):
            os.environ.pop("CLAIM_REPO", None)
            self.author("Probability")
            self.author()
        self.assertEqual(seen, ["org/claims", None])
        self.claims.begin_target_work.return_value = 1
        with (
            patch.object(work, "roadmap_areas", return_value=["Topology"]) as areas,
            patch.object(work, "roadmap_core_areas", return_value=frozenset()),
        ):
            prompt = self.author("auto")
        areas.assert_called_once()
        self.assert_open_work(prompt, "Topology")
        self.claims.begin_target_work.return_value = 0
        self.assertIn("Your target is assigned", self.author("auto"))

    def test_open_work_does_not_keep_the_items_past_the_eighth_waiting(self):
        Round.ten_items_the_first_eight_held(self)
        self.assert_open_work(self.author("Algebra"), "Algebra")
        self.assertEqual(Round.tried(self), [f"s{i}" for i in range(8)])
        self.assertIn("the next round starts at Algebra/s8", json.loads(self.status.read_text())["target"])
        self.assertIn("Your target is assigned: `s8` in `Algebra`", self.author("Algebra"))
        self.assertEqual(Round.tried(self), ["s8"])

    def test_an_unreadable_list_or_listing_does_not_fall_back(self):
        def unreadable():
            raise tc.GitHubError("HTTP 504")

        gh = self.w.gh
        self.w.gh = SimpleNamespace(open_prs=unreadable, merged_prs=gh.merged_prs)
        with self.assertRaisesRegex(tc.NoProgress, "cannot read pull requests for the target list"):
            self.author("Probability")
        self.w.gh = gh
        self.path.write_text("## Probability\n- [ ] `a` — no marker\n")
        with self.assertRaisesRegex(tc.Die, "not a target list"):
            self.author("Probability")
        self.path.unlink()
        with self.assertRaisesRegex(tc.Die, "roadmap targets: "):
            self.author("Probability")
        self.assertEqual(self.prompts, [])

    def test_open_work_is_admitted_under_max_open_prs(self):
        opts = work.RoundOpts(only=["roadmap"], agent="claude", work_model="claude", sandbox_host=True, dry_run=False)
        cfg = SimpleNamespace(wid="worker3", sbcache=self.tmp / "sb", store_dir=self.tmp / "review", state=self.tmp)
        w = SimpleNamespace(
            cfg=cfg, gh=SimpleNamespace(repo="org/repo"), claims=SimpleNamespace(), rs=None, counters=None
        )
        seen = []
        for mine in (0, 2):
            with (
                patch.dict(os.environ, {"TAUCETI_GITHUB_STATE_URL": "https://state.test", "TAUCETI_MAX_OPEN_PRS": "2"}),
                patch.object(work, "roadmap_only", return_value=None),
                patch.object(work, "mirror_creds"),
                patch("tauceti_worker.survey.me", return_value="science"),
                patch(
                    "tauceti_worker.github_state.read_survey", return_value=(True, SurveyRows([], {"science": mine}))
                ),
                patch.object(work, "dispatch", side_effect=lambda stage, _w, _sv, c, _o: seen.append(stage) or 0),
            ):
                if mine:
                    with self.assertRaisesRegex(tc.NoProgress, r"2 open PRs in selected scope \(>= 2\)"):
                        work.run_round(w, opts)
                else:
                    work.run_round(w, opts)
        self.assertEqual(seen, ["roadmap"])


class ForgejoOpenFallback(unittest.TestCase):
    author = Round.author
    setUp = ForgejoRound.setUp

    def test_open_work_on_a_forgejo_source(self):
        self.forgejo.open_prs.return_value = [
            {"number": 4, "body": marker("Algebra", "first")},
            {"number": 5, "body": marker("Algebra", "third")},
        ]
        with patch.dict(os.environ, {"TAUCETI_ROADMAP_TARGETS_FALLBACK": "1"}):
            prompt = self.author("Algebra")
            self.assertIn("## Choose a target\n- **Choose a concrete target.** Start with `Algebra`", prompt)
            self.assertNotIn("Your target is assigned", prompt)
            self.claims.begin_target_work.assert_not_called()
            self.forgejo.open_prs.return_value = None
            with self.assertRaisesRegex(tc.NoProgress, "cannot read pull requests for the target list"):
                self.author("Algebra")
        self.assertEqual(len(self.prompts), 1)


class LandingBase(unittest.TestCase):
    """A marked pull request completes its item only when it merged into the worker's base branch."""

    LIST = "<!-- tauceti-targets:v1 -->\n## Algebra\n- [ ] `prerequisite` — p\n- [ ] `dependent` — d (needs: prerequisite)\n"
    CASES = [  # (base of #41, marked?) -> the item assigned and claimed
        ("integration", True, "prerequisite"),
        ("main", True, "dependent"),
        ("integration", False, "prerequisite"),
    ]

    def setUp(self):
        Round.setUp(self)
        self.path.write_text(self.LIST)

    author = Round.author

    def body(self, marked):
        return marker("Algebra", "prerequisite") if marked else "no marker"

    def test_on_a_github_source(self):
        for base, marked, assigned in self.CASES:
            row = {"number": 41, "title": "t", "body": self.body(marked), "state": "MERGED", "baseRefName": base}
            self.w.gh = SimpleNamespace(open_prs=lambda: [], merged_prs=lambda search, limit, row=row: [row])
            self.claims.begin_target_work.reset_mock()
            self.assertIn(f"Your target is assigned: `{assigned}` in `Algebra`", self.author(), (base, marked))
            self.claims.begin_target_work.assert_called_once_with("Algebra", assigned)

    def test_on_a_forgejo_source(self):
        fixture = Forgejo()
        fixture.setUp()
        self.w.gh = fixture.source
        for base, marked, assigned in self.CASES:
            fixture.closed = [[Forgejo.pull(41, self.body(marked), base=base)]]
            fixture.found = [[{"number": 41, "body": self.body(marked), "pull_request": {"merged": True}}]]
            fixture.api.pull.side_effect = lambda _r, n, base=base: {"number": n, "base": {"ref": base}}
            fixture.source.cache.invalidate()
            self.claims.begin_target_work.reset_mock()
            with patch("tauceti_worker.worker_sources.current", return_value=fixture.source):
                prompt = self.author()
            self.assertIn(f"Your target is assigned: `{assigned}` in `Algebra`", prompt, (base, marked))
            self.claims.begin_target_work.assert_called_once_with("Algebra", assigned)

    def test_the_per_item_search_counts_only_landings_on_the_base(self):
        """30 newer landings of the same item on another branch must not hide the one on the base."""
        item = t.TargetItem("Algebra", "prerequisite", "open", "p")
        body = marker("Algebra", "prerequisite")
        fixture = Forgejo()
        fixture.setUp()
        fixture.found = [
            [{"number": n, "body": body, "pull_request": {"merged": True}} for n in range(100, 130)]
            + [{"number": 31, "body": body, "pull_request": {"merged": True}}]
        ]
        fixture.api.pull.side_effect = lambda _r, n: {
            "number": n,
            "base": {"ref": "main" if n == 31 else "integration"},
        }
        self.assertEqual(t.landed_pr(item, fixture.source), 31)
        fixture.closed = [
            [Forgejo.pull(n, body, base="integration") for n in range(100, 130)] + [Forgejo.pull(31, body)]
        ]
        self.assertEqual([d["number"] for d in fixture.source.merged_prs(t.MERGED_SEARCH, limit=1)], [31])
        searches = []
        gh = SimpleNamespace(open_prs=lambda: [], merged_prs=lambda search, limit: searches.append(search) or [])
        t.landed_pr(item, gh)
        t.live_targets(t.parse_targets(self.LIST), gh)
        self.assertTrue(searches and all("base:main" in search.split() for search in searches), searches)
        reads = SimpleNamespace(
            target_marker_prs=Mock(side_effect=lambda limit, search="": [] if search else GitHubHistoryLookup.NEWER)
        )
        with patch("tauceti_worker.worker_sources.shared_github_environment", contextlib.nullcontext):
            t.landed_pr(item, t.GitHubMarkerReads(reads))
        self.assertIn("base:main", reads.target_marker_prs.call_args.kwargs["search"].split())

    def test_the_base_branch_setting_names_the_content_base(self):
        row = {"number": 41, "body": marker("Algebra", "prerequisite"), "baseRefName": "integration"}
        item = t.TargetItem("Algebra", "prerequisite", "open", "p")
        with patch.dict(os.environ, {"TAUCETI_BASE_BRANCH": "integration"}):
            self.assertEqual(t.landed([item], [row]), {("Algebra", "prerequisite"): 41})
        self.assertEqual(t.landed([item], [row]), {})
        self.assertEqual(t.landed([item], [{"number": 41, "body": row["body"]}]), {})


class Wiring(unittest.TestCase):
    def test_setting_and_flag(self):
        with patch.dict(os.environ, {"TAUCETI_ROADMAP_TARGETS": " "}):
            self.assertIsNone(tc.roadmap_targets())
            os.environ["TAUCETI_ROADMAP_TARGETS"] = "/srv/targets.md"
            self.assertEqual(tc.roadmap_targets(), Path("/srv/targets.md"))
        parser = tc.build_parser()
        self.assertEqual(parser.parse_args(["work", "--roadmap-targets", "t.md"]).roadmap_targets, "t.md")
        self.assertEqual(parser.parse_args(["_round", "--roadmap-targets", ""]).roadmap_targets, "")
        self.assertIsNone(parser.parse_args(["work"]).roadmap_targets)

    def test_claim(self):
        cleanups = []
        claims = tc.Claims(
            SimpleNamespace(wid="worker3", state=Path(tempfile.mkdtemp())), SimpleNamespace(add_cleanup=cleanups.append)
        )
        with (
            patch("tauceti_worker.round.claims_repo", return_value="org/claims"),
            patch("tauceti_worker.round.subprocess.run", return_value=SimpleNamespace(returncode=1)) as run,
            patch.object(tc.Claims, "start_heartbeat") as heartbeat,
        ):
            self.assertEqual(claims.begin_target_work("Algebra", "a"), 1)
            self.assertEqual(run.call_args.args[0][1:3], ["acquire", "author/Algebra/a"])
            self.assertEqual(run.call_args.kwargs["env"]["CLAIM_REPO"], "org/claims")
            self.assertIsNone(claims.held)
            heartbeat.assert_not_called()
            run.return_value = SimpleNamespace(returncode=0)
            self.assertEqual(claims.begin_target_work("Algebra", "a"), 0)
            self.assertEqual(claims.held, ("author/Algebra/a", "org/claims"))
            heartbeat.assert_called_once_with("author/Algebra/a", "org/claims")
            self.assertEqual(cleanups, [claims.release])

    def test_every_source_selection_starts_with_a_list(self):
        cli = importlib.import_module("tauceti_worker.cli")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "targets.md"
            path.write_text(EXAMPLE)
            common = ["work", "--roadmap-targets", str(path), "--only", "roadmap", "--agent", "claude"]
            reached = []
            for flags in (
                ["--no-github", "--forgejo", "--new-pr-forge", "forgejo"],
                ["--forgejo", "--new-pr-forge", "forgejo"],
                ["--forgejo"],
                [],
            ):
                with (
                    patch.dict(os.environ),
                    patch.object(cli, "configure_api"),
                    patch.object(cli, "resolve_review_throttle", side_effect=RuntimeError("past the checks")),
                ):
                    for name in ("TAUCETI_WORKER_FORGES", "TAUCETI_NEW_PR_FORGE", "TAUCETI_ROADMAP_TARGETS"):
                        os.environ.pop(name, None)
                    with self.assertRaisesRegex(RuntimeError, "past the checks"):
                        cli.main(common + flags)
                    reached.append(os.environ["TAUCETI_NEW_PR_FORGE"])
        self.assertEqual(reached, ["forgejo", "forgejo", "github", "github"])

    def test_a_dashboard_worker_keeps_the_dashboards_list(self):
        """The dashboard's `L` saves a persistent worker; the manager launches it from the saved spec,
        not from the dashboard's environment, so the list has to be in the spec."""
        tui = importlib.import_module("tauceti_worker.tui")
        app = tui._dashboard_app(SimpleNamespace(logdir=Path("/nonexistent"), home=Path("/nonexistent")))
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "workers.toml"
            fake = SimpleNamespace(
                sel=tc.ALLOWED_TASKS.index("roadmap"),
                model_dial="auto",
                bubble=False,
                workers_config=config,
                notify=Mock(),
                _refresh_workers=Mock(),
            )
            with (
                patch.dict(os.environ, {"TAUCETI_ROADMAP_TARGETS": "/srv/targets.md"}),
                patch.object(wm, "ensure_manager"),
            ):
                type(app)._launch(fake, loop=True, only_selected=True)
            (spec,) = wm.load_worker_specs(config)
        self.assertEqual(spec.roadmap_targets, "/srv/targets.md")
        argv = spec.work_argv()
        self.assertEqual(argv[argv.index("--roadmap-targets") + 1], "/srv/targets.md")

    def test_copied_dashboard_commands_carry_the_list(self):
        """Copy exports commands meant for another shell, which has neither the list's variable nor
        the dashboard's directory."""
        tui = importlib.import_module("tauceti_worker.tui")
        app = tui._dashboard_app(SimpleNamespace(logdir=Path("/nonexistent"), home=Path("/nonexistent")))
        copied = []
        fake = SimpleNamespace(
            view="tasks", model_dial="auto", bubble=False, copy_to_clipboard=copied.append, push_screen=Mock()
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            cwd = os.getcwd()
            os.chdir(root)
            try:
                with patch.dict(os.environ, {"TAUCETI_ROADMAP_TARGETS": "my targets.md"}):
                    type(app).action_copy_cmd(fake)
            finally:
                os.chdir(cwd)
        (one,) = copied
        loop = next(
            a for a in fake.push_screen.call_args.args[0].__dict__.values() if isinstance(a, str) and "--loop" in a
        )
        for command in (one, loop):
            argv = shlex.split(command)
            self.assertEqual(argv[argv.index("--roadmap-targets") + 1], str(root / "my targets.md"))
        self.assertNotIn("--roadmap-targets", tui.launch_cmd(None, "auto", False, False))

    def test_a_dashboard_list_given_relative_is_saved_absolute(self):
        tui = importlib.import_module("tauceti_worker.tui")
        app = tui._dashboard_app(SimpleNamespace(logdir=Path("/nonexistent"), home=Path("/nonexistent")))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / "workers.toml"
            wm.save_worker_specs(config, [wm.WorkerSpec(id="worker1")])
            fake = SimpleNamespace(
                sel=tc.ALLOWED_TASKS.index("roadmap"),
                model_dial="auto",
                bubble=False,
                workers_config=config,
                notify=Mock(),
                _refresh_workers=Mock(),
            )
            cwd = os.getcwd()
            os.chdir(root)
            try:
                with (
                    patch.dict(os.environ, {"TAUCETI_ROADMAP_TARGETS": "targets.md"}),
                    patch.object(wm, "ensure_manager"),
                ):
                    type(app)._launch(fake, loop=True, only_selected=True)
            finally:
                os.chdir(cwd)
            first, added = wm.load_worker_specs(config)
            self.assertEqual(added.roadmap_targets, str(root / "targets.md"))
            with patch.object(wm, "ensure_manager"):
                wm.set_worker_enabled(config, "worker1", False)
            self.assertFalse(wm.load_worker_specs(config)[0].enabled)

    def test_workers_toml_key(self):
        spec = wm.WorkerSpec.from_dict({"id": "w", "only": ["roadmap"], "roadmap_targets": "/srv/targets.md"}, 0)
        self.assertEqual(spec.as_dict()["roadmap_targets"], "/srv/targets.md")
        argv = spec.work_argv()
        self.assertEqual(argv[argv.index("--roadmap-targets") + 1], "/srv/targets.md")
        self.assertEqual(tc.build_parser().parse_args(argv[3:]).roadmap_targets, "/srv/targets.md")
        self.assertNotIn("--roadmap-targets", wm.WorkerSpec(id="plain").work_argv())
        self.assertNotIn("roadmap_targets", wm.WorkerSpec(id="plain").as_dict())
        self.assertNotEqual(spec.fingerprint(), wm.WorkerSpec(id="w", only=("roadmap",)).fingerprint())
        with self.assertRaisesRegex(wm.WorkersError, r"workers\[0\].roadmap_targets must be an absolute path"):
            wm.WorkerSpec.from_dict({"id": "w", "roadmap_targets": "targets.md"}, 0)
        lines = wm._worker_configuration_lines({"spec": spec.as_dict()}, 100)
        self.assertTrue(any("targets: /srv/targets.md" in line for line in lines), lines)

    def test_fallback_setting(self):
        parser = tc.build_parser()
        self.assertTrue(parser.parse_args(["work", "--roadmap-targets-fallback"]).roadmap_targets_fallback)
        self.assertFalse(parser.parse_args(["_round", "--no-roadmap-targets-fallback"]).roadmap_targets_fallback)
        self.assertIsNone(parser.parse_args(["work"]).roadmap_targets_fallback)
        for raw, on in (("1", True), ("0", False), ("", False)):
            with patch.dict(os.environ, {"TAUCETI_ROADMAP_TARGETS_FALLBACK": raw}):
                self.assertEqual(tc.roadmap_targets_fallback(), on)
        listed = {"id": "w", "only": ["roadmap"], "roadmap_targets": "/srv/targets.md"}
        spec = wm.WorkerSpec.from_dict({**listed, "roadmap_targets_fallback": True}, 0)
        self.assertTrue(spec.as_dict()["roadmap_targets_fallback"])
        argv = spec.work_argv()
        self.assertIn("--roadmap-targets-fallback", argv)
        self.assertTrue(tc.build_parser().parse_args(argv[3:]).roadmap_targets_fallback)
        plain = wm.WorkerSpec.from_dict(listed, 0)
        self.assertNotIn("roadmap_targets_fallback", plain.as_dict())
        self.assertNotIn("--roadmap-targets-fallback", plain.work_argv())
        self.assertNotEqual(spec.fingerprint(), plain.fingerprint())
        with self.assertRaisesRegex(wm.WorkersError, r"workers\[0\].roadmap_targets_fallback"):
            wm.WorkerSpec.from_dict({**listed, "roadmap_targets_fallback": "yes"}, 0)
        lines = wm._worker_configuration_lines({"spec": spec.as_dict()}, 100)
        self.assertTrue(any("open work when the list offers none" in line for line in lines), lines)
        tui = importlib.import_module("tauceti_worker.tui")
        command = tui.launch_cmd(None, "auto", False, True, roadmap_targets="/srv/t.md", roadmap_targets_fallback=True)
        self.assertEqual(command[-3:], ["--roadmap-targets", "/srv/t.md", "--roadmap-targets-fallback"])
        self.assertNotIn("--roadmap-targets-fallback", tui.launch_cmd(None, "auto", False, True))

    def test_the_fallback_reaches_loop_children(self):
        cli = importlib.import_module("tauceti_worker.cli")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "targets.md"
            path.write_text(EXAMPLE)
            argv = ["work", "--roadmap-targets", str(path), "--roadmap-targets-fallback", "--only", "roadmap"]
            with (
                patch.dict(os.environ),
                patch.object(cli, "configure_api"),
                patch.object(cli, "resolve_review_throttle", side_effect=RuntimeError("past the checks")),
            ):
                os.environ.pop("TAUCETI_ROADMAP_TARGETS_FALLBACK", None)
                with self.assertRaisesRegex(RuntimeError, "past the checks"):
                    cli.main([*argv, "--agent", "claude"])
                self.assertEqual(os.environ["TAUCETI_ROADMAP_TARGETS_FALLBACK"], "1")

    def test_workers_toml_goal_keys(self):
        spec = wm.WorkerSpec.from_dict({"id": "w", "only": ["roadmap"], "goal": "PadicSimpson", "goal_only": True}, 0)
        self.assertEqual((spec.as_dict()["goal"], spec.as_dict()["goal_only"]), ("PadicSimpson", True))
        parsed = tc.build_parser().parse_args(spec.work_argv()[3:])
        self.assertEqual((parsed.goal, parsed.goal_only), ("PadicSimpson", True))
        unset = wm.WorkerSpec.from_dict({"id": "w", "only": ["roadmap"]}, 0)
        self.assertIsNone(unset.goal)
        self.assertFalse({"--goal", "--goal-only", "--no-goal-only"} & set(unset.work_argv()))
        self.assertNotIn("goal", unset.as_dict())
        blank = wm.WorkerSpec.from_dict({"id": "w", "only": ["roadmap"], "goal": " "}, 0)
        self.assertEqual((blank.goal, blank.as_dict()["goal"]), ("", ""))
        self.assertNotEqual(blank.fingerprint(), unset.fingerprint())
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "workers.toml"
            wm._write_worker_specs(config, [blank])
            self.assertEqual(wm.load_worker_specs(config), [blank])
        self.assertNotIn("goal_only", wm.WorkerSpec.from_dict({"id": "w", "goal": "G"}, 0).as_dict())
        self.assertNotEqual(
            spec.fingerprint(), wm.WorkerSpec(id="w", only=("roadmap",), goal="Other", goal_only=True).fingerprint()
        )
        self.assertNotEqual(
            spec.fingerprint(), wm.WorkerSpec(id="w", only=("roadmap",), goal="PadicSimpson").fingerprint()
        )
        with self.assertRaisesRegex(wm.WorkersError, r"workers\[0\] goal and roadmap_targets are exclusive"):
            wm.WorkerSpec.from_dict({"id": "w", "goal": "G", "roadmap_targets": "/srv/targets.md"}, 0)
        with self.assertRaisesRegex(wm.WorkersError, r"workers\[0\].goal_only requires goal"):
            wm.WorkerSpec.from_dict({"id": "w", "goal_only": True}, 0)
        with self.assertRaisesRegex(wm.WorkersError, r"workers\[0\].goal: goal '\.\./x'"):
            wm.WorkerSpec.from_dict({"id": "w", "goal": "../x"}, 0)
        lines = wm._worker_configuration_lines({"spec": spec.as_dict()}, 100)
        self.assertTrue(any("goal: PadicSimpson (only)" in line for line in lines), lines)

    def test_a_definitions_goal_settings_override_the_managers_environment(self):
        for raw, want in (
            ({"goal": ""}, (None, False)),
            ({"goal": "G"}, ("G", False)),
            ({"goal": "G", "goal_only": False}, ("G", False)),
            ({"goal": "G", "goal_only": True}, ("G", True)),
            ({}, ("Inherited", True)),
        ):
            with self.subTest(raw=raw), patch.dict(os.environ, {"TAUCETI_GOAL": "Inherited", "TAUCETI_GOAL_ONLY": "1"}):
                spec = wm.WorkerSpec.from_dict({"id": "w", "only": ["roadmap"], **raw}, 0)
                args = tc.build_parser().parse_args([*spec.work_argv()[3:], "--dry-run"])
                with (
                    patch.object(tc.cli, "configure_api"),
                    patch.object(tc.cli, "normalize_claude_usage_credentials"),
                    patch.object(tc.cli, "resolve_review_throttle", side_effect=StopIteration),
                    self.assertRaises(StopIteration),
                ):
                    tc.cli.cmd_work(args, only=["roadmap"], agent="auto", one_round=True)
                self.assertEqual((tc.goal(), tc.goal_only()), want)

    def test_workers_add_goal(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "workers.toml"
            with patch.object(wm, "ensure_manager"), contextlib.redirect_stdout(io.StringIO()):
                args = ["workers", "--config", str(config), "add", "--only", "roadmap", "--goal", "G", "--goal-only"]
                self.assertEqual(wm.cmd_workers(tc.build_parser().parse_args(args)), 0)
            (spec,) = wm.load_worker_specs(config)
        self.assertEqual((spec.goal, spec.goal_only), ("G", True))

    def test_a_dashboard_worker_keeps_the_dashboards_goal(self):
        tui = importlib.import_module("tauceti_worker.tui")
        app = tui._dashboard_app(SimpleNamespace(logdir=Path("/nonexistent"), home=Path("/nonexistent")))
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "workers.toml"
            fake = SimpleNamespace(
                sel=tc.ALLOWED_TASKS.index("roadmap"),
                model_dial="auto",
                bubble=False,
                workers_config=config,
                notify=Mock(),
                _refresh_workers=Mock(),
            )
            with (
                patch.dict(os.environ, {"TAUCETI_GOAL": "G", "TAUCETI_GOAL_ONLY": "1"}),
                patch.object(wm, "ensure_manager"),
            ):
                os.environ.pop("TAUCETI_ROADMAP_TARGETS", None)
                type(app)._launch(fake, loop=True, only_selected=True)
            (spec,) = wm.load_worker_specs(config)
        self.assertEqual((spec.goal, spec.goal_only), ("G", True))
        self.assertEqual(tui.launch_cmd(None, "auto", False, True, goal="G")[-2:], ["--goal", "G"])

    def test_both_protocol_reports_carry_goal(self):
        cli = importlib.import_module("tauceti_worker.cli")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["_fleet-protocol"]), 0)
        self.assertEqual(json.loads(out.getvalue())["goal"], 1)
        self.assertEqual(json.loads(out.getvalue())["targets_format"], 2)


GOAL = """# Goal: the strong law
<!-- tauceti-targets:v1 -->
<!-- fingerprint-rule: 1 -->

## MeasureTheory
- [x] `MT.1.1` — Borel–Cantelli (needs: none; fp: 0123456789ab)
- [ ] `MT.1.2` — zero-one law (needs: `MT.1.1`; fp: 89abcdef0123)

## Probability
- [~] `P.2.1` — truncation (needs: none; fp: 456789abcdef; held: route choice between §2.1 and §2.2)
- [ ] `P.2.2` — the strong law (needs: `MT.1.2`, `P.2.1`; partial: #17; fp: cdef01234567)
"""


class Goal(unittest.TestCase):
    """--goal NAME: the list is goals/NAME-items.md of the round's roadmap checkout."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="goal-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.goals = self.tmp / "refs" / "roadmap" / "goals"
        self.goals.mkdir(parents=True)
        (self.goals / "LLN-items.md").write_text(GOAL)
        env = {
            "TAUCETI_GOAL": "LLN",
            "TAUCETI_GOAL_ONLY": "",
            "TAUCETI_ROADMAP_TARGETS": "",
            "TAUCETI_RUNTIME_STATUS": str(self.tmp / "status.json"),
            "TAUCETI_RESPECT_CLAIMS": "false",
            "TAUCETI_ROADMAP_SKIP": "",
        }
        self.prompts = []
        self.fetched = []

        def fetch(repo, dest):
            self.fetched.append(repo)
            Path(dest).mkdir(parents=True, exist_ok=True)
            return True

        for item in (
            patch.dict(os.environ, env),
            patch.object(work, "ensure_fork", return_value="alice/TauCeti"),
            patch.object(work, "avoid_list", return_value="none"),
            patch.object(work, "fetch_ref", side_effect=fetch),
            patch.object(work, "prepare_checkout", return_value=True),
            patch.object(work, "claims_repo", return_value="org/claims"),
            patch.object(work, "roadmap_areas", return_value=["MeasureTheory", "Probability", "Topology"]),
            patch.object(
                work, "run_agent_host", side_effect=lambda cwd, prompt, *a, **k: self.prompts.append(prompt) or 0
            ),
        ):
            item.start()
            self.addCleanup(item.stop)
        self.claims = SimpleNamespace(begin_target_work=Mock(return_value=0))
        cfg = SimpleNamespace(state=self.tmp, wid="worker3", checkout=self.tmp / "checkout", logdir=self.tmp / "logs")
        self.w = SimpleNamespace(cfg=cfg, gh=github(), claims=self.claims)

    def author(self, area="auto"):
        opts = SimpleNamespace(agent_name="Claude Code", work_model="claude", source=None)
        work.do_roadmap(self.w, None, SimpleNamespace(reason=area, pr=0, head=""), opts, bubble=False)
        return self.prompts[-1]

    def test_the_goal_file_of_the_checkout_assigns_the_item(self):
        prompt = self.author()
        self.assertIn("Your target is assigned: `MT.1.2` in `MeasureTheory`", prompt)
        self.claims.begin_target_work.assert_called_once_with("MeasureTheory", "MT.1.2")
        self.assertEqual(self.fetched.count(tc.ROADMAP), 1)

    def test_fingerprint_and_held_clauses_parse_beside_partial(self):
        listed = t.load_goal(self.tmp / "refs" / "roadmap", "LLN")
        held, law = listed.find("P.2.1"), listed.find("P.2.2")
        self.assertEqual((held.status, held.needs), ("inflight", ()))
        self.assertIn("held: route choice between §2.1 and §2.2", held.meta)
        self.assertEqual(law.needs, ("MT.1.2", "P.2.1"))
        self.assertEqual(t.partial_prs(law), {17})
        self.assertIn("fp: cdef01234567", law.meta)

    def test_a_missing_or_unmarked_goal_stops_the_round(self):
        for name, text, why in (
            ("Absent", None, "goal Absent: goals/Absent-items.md in the roadmap checkout"),
            ("Draft", GOAL.replace("<!-- tauceti-targets:v1 -->", ""), "goal Draft: .*tauceti-targets:v1"),
            ("Broken", GOAL.replace("`MT.1.2` —", "MT.1.2 —"), "goal Broken: .*target list: "),
        ):
            if text is not None:
                (self.goals / f"{name}-items.md").write_text(text)
            with self.subTest(name=name), patch.dict(os.environ, {"TAUCETI_GOAL": name}):
                with self.assertRaisesRegex(tc.Die, why):
                    self.author()
        self.assertEqual(self.prompts, [])
        self.claims.begin_target_work.assert_not_called()
        with self.assertRaisesRegex(tc.Die, "a goal name is"):
            t.check_goal_name("../LLN")

    def test_a_goal_and_a_target_list_are_exclusive(self):
        with patch.dict(os.environ, {"TAUCETI_ROADMAP_TARGETS": str(self.goals / "LLN-items.md")}):
            with self.assertRaisesRegex(tc.Die, "exclusive"):
                self.author()

    def test_with_nothing_eligible_an_ordinary_round_runs_in_a_goal_area(self):
        self.w.gh = github(open_bodies=[marker("MeasureTheory", "MT.1.2")])
        with patch.dict(os.environ, {"TAUCETI_ROADMAP_SKIP": "MeasureTheory"}):
            for _ in range(5):
                prompt = self.author()
                self.assertIn("- **Choose a concrete target.** Start with `Probability`", prompt)
                self.assertNotIn("Your target is assigned", prompt)
        self.claims.begin_target_work.assert_not_called()

    def test_the_fallback_resolves_the_ordinary_claim_namespace(self):
        seen = []
        work.run_agent_host.side_effect = lambda cwd, prompt, *a, **k: (
            seen.append(os.environ.get("CLAIM_REPO")) or self.prompts.append(prompt) or 0
        )
        with patch.dict(os.environ, {"TAUCETI_ROADMAP_SKIP": "MeasureTheory"}):
            os.environ.pop("CLAIM_REPO", None)
            self.w.gh = github(open_bodies=[marker("MeasureTheory", "MT.1.2")])
            self.author()
            with patch.object(work, "claims_repo", side_effect=tc.GitHubError("HTTP 504")):
                self.author()
            self.claims.begin_target_work.assert_not_called()
        with patch.dict(os.environ, {}):
            os.environ.pop("CLAIM_REPO", None)
            self.w.gh = github()
            self.author()
        self.assertEqual(seen, ["org/claims", "alice/TauCeti", None])
        self.claims.begin_target_work.assert_called_once_with("MeasureTheory", "MT.1.2")

    def test_the_fallback_never_draws_a_skipped_area(self):
        self.w.gh = github(open_bodies=[marker("MeasureTheory", "MT.1.2")])
        with patch.dict(os.environ, {"TAUCETI_ROADMAP_SKIP": "MeasureTheory,Probability"}):
            with self.assertRaisesRegex(tc.NoProgress, "in --roadmap-skip: MeasureTheory, Probability") as ended:
                self.author()
        self.assertNotIsInstance(ended.exception, tc.NoEligibleTarget)
        self.assertEqual(self.prompts, [])

    def test_a_pinned_area_outside_the_goal_authors_nothing(self):
        self.w.gh = github(open_bodies=[marker("MeasureTheory", "MT.1.2")])
        with self.assertRaisesRegex(tc.NoProgress, "Topology is not one of its areas"):
            self.author("Topology")
        self.assertIn("Start with `Probability`", self.author("Probability"))

    def test_goal_only_keeps_the_round_to_the_goal(self):
        self.w.gh = github(open_bodies=[marker("MeasureTheory", "MT.1.2")])
        with patch.dict(os.environ, {"TAUCETI_GOAL_ONLY": "1"}):
            with self.assertRaisesRegex(tc.NoEligibleTarget, "offers nothing to author"):
                self.author()
        self.assertEqual(self.prompts, [])

    def test_a_failed_read_is_not_nothing_eligible(self):
        def unreadable():
            raise tc.GitHubError("HTTP 504")

        self.w.gh.open_prs = unreadable
        with self.assertRaisesRegex(tc.NoProgress, "cannot read pull requests") as ended:
            self.author()
        self.assertNotIsInstance(ended.exception, tc.NoEligibleTarget)
        self.assertEqual(self.prompts, [])


class MarkerBasis(unittest.TestCase):
    """Markers record the fingerprint, its rule and the roadmap commit; a held item is released only
    by a marker for its own fingerprint, or by one that records none."""

    def setUp(self):
        self.listed = t.parse_targets(GOAL)

    def merged(self, *bodies):
        return [{"number": 40 + n, "body": body, "baseRefName": "main"} for n, body in enumerate(bodies)]

    def test_the_list_supplies_fingerprint_rule_and_hold(self):
        held, law = self.listed.find("P.2.1"), self.listed.find("P.2.2")
        self.assertEqual((held.fp, held.fp_rule, held.held), ("456789abcdef", 1, True))
        self.assertEqual((law.fp, law.fp_rule, law.held), ("cdef01234567", 1, False))
        self.assertNotIn("fingerprint-rule", self.listed.preamble)
        plain = t.parse_targets(EXAMPLE).find("strong-law")
        self.assertEqual((plain.fp, plain.fp_rule, plain.held), (None, None, False))

    def test_markers_carry_the_basis_and_still_read_as_the_item(self):
        sha = "a" * 40
        complete, partial = t.target_markers(self.listed.find("MT.1.2"), sha)
        self.assertEqual(
            complete,
            '<!--tauceti-target:v1 {"focus":"MeasureTheory","id":"MT.1.2","fp":"89abcdef0123","fp_rule":1,'
            f'"roadmap_sha":"{sha}"}}-->',
        )
        self.assertTrue(partial.endswith(f'"roadmap_sha":"{sha}","partial":true}}-->'))
        self.assertEqual(t.marker_keys(complete), ({("MeasureTheory", "MT.1.2")}, set()))
        self.assertEqual(t.marker_keys(partial)[1], {("MeasureTheory", "MT.1.2")})
        self.assertIn("MT.1.2", t.search_id(t.search_phrases(t._item_search(self.listed.find("MT.1.2")))))
        self.assertTrue(t.body_matches(complete, ['"id":"MT.1.2"']))
        unmarked = t.parse_targets(EXAMPLE).find("strong-law")
        self.assertEqual(
            t.target_markers(unmarked, sha)[0], '<!--tauceti-target:v1 {"focus":"Probability","id":"strong-law"}-->'
        )

    def test_an_old_landing_for_a_reused_slug_does_not_release_a_held_item(self):
        held = self.listed.find("P.2.1")
        own = marker("Probability", "P.2.1", fp="456789abcdef", fp_rule=1)
        for body, done in (
            (marker("Probability", "P.2.1", fp="000000000000", fp_rule=1, roadmap_sha="b" * 40), False),
            (marker("Probability", "P.2.1", fp="456789abcdef", fp_rule=2), False),
            (marker("Probability", "P.2.1", partial=True, fp="456789abcdef", fp_rule=1), False),
            (own, True),
            (marker("Probability", "P.2.1"), False),
            (marker("Probability", "P.2.1", fp="456789abcdef"), False),
            (marker("Probability", "P.2.1", fp="456789abcdef", fp_rule=True), False),
        ):
            with self.subTest(body=body):
                self.assertEqual(("Probability", "P.2.1") in t.landed([held], self.merged(body)), done)
        # a list without a rule line names no rule, so no marker releases what it holds
        ruleless = replace(held, fp_rule=None)
        for body in (marker("Probability", "P.2.1", fp="456789abcdef"), own):
            with self.subTest(ruleless=body):
                self.assertNotIn(("Probability", "P.2.1"), t.landed([ruleless], self.merged(body)))
        unheld = self.listed.find("MT.1.2")
        other = marker("MeasureTheory", "MT.1.2", fp="000000000000", fp_rule=1)
        self.assertIn(("MeasureTheory", "MT.1.2"), t.landed([unheld], self.merged(other)))

    def test_a_malformed_marker_elsewhere_is_ignored(self):
        malformed = '<!--tauceti-target:v1 {"focus":[],"id":"other"}-->'
        own = marker("Probability", "P.2.1", fp="456789abcdef", fp_rule=1)
        held = self.listed.find("P.2.1")
        self.assertEqual(t.landed([held], self.merged(malformed, own)), {("Probability", "P.2.1"): 41})
        live = t.live_targets(self.listed, github(merged=[(40, malformed)], older=[(43, own)]))
        self.assertEqual(status(live)["P.2.1"], "done")

    def test_the_dependent_of_a_held_item_waits_through_the_live_view(self):
        stale = marker("Probability", "P.2.1", fp="000000000000", fp_rule=1)
        done = marker("MeasureTheory", "MT.1.2", fp="89abcdef0123", fp_rule=1)
        live = t.live_targets(self.listed, github(merged=[(41, done), (42, stale)]))
        self.assertEqual(status(live)["P.2.1"], "inflight")
        with self.assertRaisesRegex(tc.NoEligibleTarget, "wait on needs"):
            t.candidates(live, "auto", [])
        unknown = marker("Probability", "P.2.1")
        live = t.live_targets(self.listed, github(merged=[(41, done)], older=[(43, unknown)]))
        self.assertEqual(status(live)["P.2.1"], "inflight")
        own = marker("Probability", "P.2.1", fp="456789abcdef", fp_rule=1)
        live = t.live_targets(self.listed, github(merged=[(41, done)], older=[(43, own)]))
        self.assertEqual(status(live)["P.2.1"], "done")
        self.assertEqual([it.slug for it in t.candidates(live, "auto", [])], ["P.2.2"])

    def test_a_goal_round_marks_the_roadmap_checkout_it_was_given(self):
        goal_round = Goal("test_the_goal_file_of_the_checkout_assigns_the_item")
        goal_round.setUp()
        self.addCleanup(goal_round.doCleanups)
        with patch.object(work, "roadmap_head", return_value="c" * 40):
            prompt = goal_round.author()
        complete, partial = os.environ["TAUCETI_TARGET_MARKER"].splitlines()
        self.assertIn('"fp":"89abcdef0123","fp_rule":1,"roadmap_sha":"' + "c" * 40 + '"}-->', complete)
        self.assertEqual(prompt.count(complete), 1)
        self.assertEqual(prompt.count(partial), 1)


if __name__ == "__main__":
    unittest.main()
