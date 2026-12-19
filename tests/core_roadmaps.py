#!/usr/bin/env python3
"""Core roadmaps: which roadmaps a round that chooses its own area may choose, and --all-roadmaps."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tauceti_worker import cli, work_units
from tauceti_worker.config import NoProgress, all_roadmaps, core_areas

AREAS = ["Algebra", "MusicTheory", "PDE"]
WORKER = SimpleNamespace(cfg=SimpleNamespace(wid="a"), gh=None)


def roadmaps(root: Path, files: dict) -> Path:
    """A roadmap directory with one `metadata.toml` per entry (None: a roadmap without one)."""
    for area, text in files.items():
        (root / area).mkdir(parents=True)
        if text is not None:
            (root / area / "metadata.toml").write_text(text)
    return root


class CoreRoadmaps(unittest.TestCase):
    def setUp(self):
        patcher = patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("TAUCETI_ALL_ROADMAPS", "TAUCETI_ROADMAP_SKIP"):
            os.environ.pop(name, None)

    def draw(self, core, *, skip=(), focus=()):
        with (
            patch.object(work_units, "roadmap_areas", return_value=AREAS),
            patch.object(work_units, "roadmap_core_areas", return_value=core) as read,
            patch.object(work_units, "roadmap_skip", return_value=list(skip)),
            patch.object(work_units.random, "choice", side_effect=lambda areas: ",".join(areas)),
        ):
            return work_units.random_roadmap_area(WORKER, focus=list(focus)), read.called

    def test_only_a_true_core_key_marks_a_roadmap_core(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = roadmaps(
                Path(tmp),
                {
                    "Algebra": 'topic = "math.RA"\ncore = true\n',
                    "MusicTheory": 'topic = "math.HO"\n',
                    "PDE": 'topic = "math.AP"\ncore = false\n',
                    "Quoted": 'topic = "math.NT"\ncore = "true"\n',
                    "Broken": "core = = true\n",
                    "Bare": None,
                },
            )
            self.assertEqual(core_areas(root), {"Algebra"})
            self.assertEqual(core_areas(Path(tmp) / "missing"), frozenset())

    def test_the_draw_keeps_to_core_roadmaps(self):
        self.assertEqual(self.draw(frozenset({"Algebra", "PDE"})), ("Algebra,PDE", True))

    def test_all_roadmaps_draws_from_every_area_without_reading_the_markers(self):
        os.environ["TAUCETI_ALL_ROADMAPS"] = "1"
        self.assertTrue(all_roadmaps())
        self.assertEqual(self.draw(frozenset({"Algebra"})), ("Algebra,MusicTheory,PDE", False))
        os.environ["TAUCETI_ALL_ROADMAPS"] = "0"
        self.assertFalse(all_roadmaps())

    def test_a_repository_that_marks_none_core_has_every_area_eligible(self):
        self.assertEqual(self.draw(frozenset())[0], "Algebra,MusicTheory,PDE")

    def test_unreadable_markers_leave_the_choice_to_the_agent(self):
        self.assertEqual(self.draw(None)[0], "any")

    def test_skipping_every_core_area_authors_nothing(self):
        with self.assertRaisesRegex(NoProgress, "every core area is in --roadmap-skip"):
            self.draw(frozenset({"Algebra", "PDE"}), skip=["Algebra", "PDE"])

    def test_a_fleet_focus_names_its_own_areas(self):
        self.assertEqual(self.draw(frozenset({"Algebra"}), focus=["MusicTheory"]), ("MusicTheory", False))

    def test_the_prompt_confines_only_an_unpinned_round(self):
        with tempfile.TemporaryDirectory() as tmp:
            marked = roadmaps(Path(tmp) / "marked", {"Algebra": "core = true\n", "MusicTheory": ""})
            unmarked = roadmaps(Path(tmp) / "unmarked", {"Algebra": "", "MusicTheory": ""})
            rule = work_units.core_rule("any", marked)
            self.assertIn("`metadata.toml` sets `core = true`", rule)
            self.assertIn("need not be core", rule)
            self.assertEqual(work_units.core_rule("", marked), rule)
            self.assertEqual(work_units.core_rule("MusicTheory", marked), "")
            self.assertEqual(work_units.core_rule("any", unmarked), "")
            os.environ["TAUCETI_ALL_ROADMAPS"] = "1"
            self.assertEqual(work_units.core_rule("any", marked), "")

    def test_do_roadmap_renders_the_rule_from_its_own_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            cap = {}

            def fetch(repo, dest):
                dest = Path(dest)
                dest.mkdir(parents=True, exist_ok=True)
                if dest.name == "roadmap" and not (dest / "TauCetiRoadmap").exists():
                    roadmaps(dest / "TauCetiRoadmap", {"Algebra": "core = true\n", "MusicTheory": ""})
                return True

            def render(area):
                cap.clear()
                work_units.do_roadmap(
                    SimpleNamespace(
                        cfg=SimpleNamespace(state=state, wid="w", checkout=state / "checkout", logdir=state / "logs"),
                        gh=None,
                    ),
                    None,
                    SimpleNamespace(reason=area, pr=0, head=""),
                    SimpleNamespace(agent_name="Claude Code", work_model="claude", source=None),
                    bubble=False,
                )
                return cap["prompt"]

            os.environ["TAUCETI_RESPECT_CLAIMS"] = "false"
            with (
                patch.object(work_units, "ensure_fork", return_value="alice/TauCeti"),
                patch.object(work_units, "avoid_list", return_value="none"),
                patch.object(work_units, "fetch_ref", side_effect=fetch),
                patch.object(work_units, "prepare_checkout", return_value=True),
                patch.object(
                    work_units,
                    "run_agent_host",
                    side_effect=lambda cwd, prompt, *a, **k: cap.update(prompt=prompt) or 0,
                ),
            ):
                for helper in ("0", "1"):  # both prompt variants
                    os.environ["TAUCETI_VERIFY_HELPER"] = helper
                    self.assertIn(
                        "that is not listed in `none` and whose `metadata.toml` sets `core = true`", render("")
                    )
                    self.assertNotIn("core = true", render("MusicTheory"))
                    os.environ["TAUCETI_ALL_ROADMAPS"] = "1"
                    self.assertIn("that is not listed in `none`. Read its", render(""))
                    del os.environ["TAUCETI_ALL_ROADMAPS"]

    def test_work_and_round_accept_the_flag(self):
        parser = cli.build_parser()
        self.assertIsNone(parser.parse_args(["work"]).all_roadmaps)
        self.assertTrue(parser.parse_args(["work", "--all-roadmaps"]).all_roadmaps)
        self.assertFalse(parser.parse_args(["work", "--no-all-roadmaps"]).all_roadmaps)
        self.assertTrue(parser.parse_args(["_round", "--all-roadmaps"]).all_roadmaps)
        # `workers add` writes the setting only when one of the two flags is given.
        self.assertIsNone(parser.parse_args(["workers", "add"]).all_roadmaps)
        self.assertFalse(parser.parse_args(["workers", "add", "--no-all-roadmaps"]).all_roadmaps)

    def test_a_managed_worker_keeps_its_explicit_choice_over_the_inherited_one(self):
        from tauceti_worker import worker_manager as wm

        draws, prints = {}, set()
        for name, raw in (("omitted", {}), ("false", {"all_roadmaps": False}), ("true", {"all_roadmaps": True})):
            spec = wm.WorkerSpec.from_dict({"id": "w", **raw}, 0)
            self.assertEqual(wm.WorkerSpec.from_dict(spec.as_dict(), 0), spec, name)
            prints.add(spec.fingerprint())
            # The runner inherits the manager's environment.
            os.environ["TAUCETI_ALL_ROADMAPS"] = "1"
            cli.apply_all_roadmaps(cli.build_parser().parse_args(spec.work_argv()[3:]))
            draws[name] = self.draw(["Algebra"])[0]
        self.assertEqual(len(prints), 3)
        self.assertEqual(
            draws, {"omitted": "Algebra,MusicTheory,PDE", "false": "Algebra", "true": "Algebra,MusicTheory,PDE"}
        )


if __name__ == "__main__":
    unittest.main()
