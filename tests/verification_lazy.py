#!/usr/bin/env python3
"""Lazy build for `tauceti verify`: the import graph, the planned build set and the cache-map fetch."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import verification as fixtures

from tauceti_worker import verification
from tauceti_worker import verification_lazy as lazy
from tauceti_worker.verification import Verification
from tauceti_worker.verification_lazy import Unplannable, parse_header


def scoped(*modules):
    return dict(mode="scoped", reason="", modules=list(modules), merge_base="m" * 40)


class Header(unittest.TestCase):
    def test_imports_in_every_form(self):
        text = """/-
Copyright (c) 2026. /- nested -/ still a comment
import Not.An.Import
-/
module

-- a comment
import Mathlib.Data.Nat.Basic  -- trailing comment
public import TauCeti.A
meta import TauCeti.B
public meta import TauCeti.C
import all TauCeti.D
import TauCeti.E import TauCeti.F
/-! Module docstring
import TauCeti.InDocstring
-/
import TauCeti.AfterDocstring
namespace Foo
import TauCeti.NotAHeaderLine
"""
        self.assertEqual(
            parse_header(text),
            [
                "Mathlib.Data.Nat.Basic",
                "TauCeti.A",
                "TauCeti.B",
                "TauCeti.C",
                "TauCeti.D",
                "TauCeti.E",
                "TauCeti.F",
                "TauCeti.AfterDocstring",
            ],
        )

    def test_header_ends_at_the_first_command(self):
        self.assertEqual(parse_header("module\npublic section\nimport TauCeti.A\n"), [])
        self.assertEqual(parse_header("theorem t : True := trivial\n"), [])
        self.assertEqual(parse_header(""), [])
        self.assertEqual(parse_header("\ufeffimport TauCeti.A\r\nimport TauCeti.B\r\n"), ["TauCeti.A", "TauCeti.B"])
        self.assertEqual(parse_header("import TauCeti.A--no space\n"), ["TauCeti.A"])

    def test_unreadable_names_are_refused(self):
        with self.assertRaises(Unplannable):
            parse_header("import «TauCeti.A»\n")
        with self.assertRaises(Unplannable):
            parse_header("import\n")

    def test_header_longer_than_the_first_read_is_read_in_full(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "Long.lean"
            path.write_text("/-\n" + "x" * 20000 + "\n-/\nmodule\nimport TauCeti.Late\n" + "-- tail\n" * 3000)
            self.assertEqual(lazy.header_imports(path), ["TauCeti.Late"])
            path.write_text("import TauCeti.A\n" + "y" * 40000)
            self.assertEqual(lazy.header_imports(path), ["TauCeti.A"])


class Fixture(unittest.TestCase):
    """The receipts fixture (a Git checkout, fake Lake and Lean, private state) without its tests."""

    setUp = fixtures.Receipts.setUp
    verify = fixtures.Receipts.verify
    calls = fixtures.Receipts.calls

    def library(self, **imports):
        """Write TauCeti/<name>.lean for each module with the modules it imports, and commit them to main."""
        for name, deps in imports.items():
            text = "module\n\n" + "".join(f"import {dep}\n" for dep in deps) + "\ntheorem t : True := trivial\n"
            fixtures.write(self.root, f"TauCeti/{name}.lean", text)
        fixtures.git(self.root, "add", ".")
        fixtures.git(self.root, "commit", "-qm", "library")
        self.base = fixtures.git(self.root, "rev-parse", "HEAD")
        fixtures.git(self.root, "update-ref", "refs/remotes/origin/main", self.base)
        os.environ["TAUCETI_VERIFY_BASE"] = self.base

    def edit(self, name):
        path = self.root / f"TauCeti/{name}.lean"
        path.write_text(path.read_text() + "\n-- edited\n")


class Graph(Fixture):
    """Planning against a real Git checkout."""

    def test_changed_modules_and_their_transitive_importers(self):
        self.library(
            A=["Mathlib.Init"],
            B=["TauCeti.A"],
            C=["TauCeti.B", "Mathlib.Order.Basic"],
            D=["Mathlib.Init"],
            E=["TauCeti.D"],
        )
        self.edit("A")
        result = self.verify(stage="build", lazy_build=True)
        self.assertEqual(result["status"], "success", result.get("error"))
        summary = result["phases"]["build"]["lazy"]
        self.assertEqual((summary["mode"], summary["changed"], summary["importers"]), ("lazy", 1, 2))
        self.assertEqual(
            self.calls(),
            [
                "cache get --service tauceti-public --repo TauCetiProject/TauCeti --mappings-only --max-revs=100 AXIOMS=",
                "build --iofail +TauCeti.A +TauCeti.B +TauCeti.C AXIOMS=",
            ],
        )
        self.assertEqual(summary["cache_revision"], "a" * 40)
        self.assertEqual((summary["built"], summary["built_outside_count"]), (3, 0))

    def test_modules_named_for_lint_are_fetched_without_their_importers(self):
        self.library(A=[], B=["TauCeti.A"], D=[], E=["TauCeti.D"])
        self.edit("A")
        names = self.home / "lint-modules.txt"
        names.write_text("TauCeti.D\nTauCeti.Missing\n")
        result = self.verify(stage="build", lazy_build=True, lint_modules=names)
        self.assertEqual(result["status"], "success", result.get("error"))
        summary = result["phases"]["build"]["lazy"]
        self.assertEqual((summary["changed"], summary["importers"], summary["lint_modules"]), (1, 1, 1))
        self.assertEqual(self.calls()[-1], "build --iofail +TauCeti.A +TauCeti.B +TauCeti.D AXIOMS=")

    def test_new_module_is_built_whether_or_not_anything_imports_it(self):
        self.library(A=[], B=["TauCeti.A"])
        fixtures.write(self.root, "TauCeti/New.lean", "module\n")
        result = self.verify(stage="build", lazy_build=True)
        self.assertEqual(result["status"], "success", result.get("error"))
        self.assertEqual(self.calls()[-1], "build --iofail +TauCeti.New AXIOMS=")

    def test_root_module_joins_when_it_imports_a_target(self):
        self.library(A=[], B=["TauCeti.A"])
        fixtures.write(self.root, "TauCeti.lean", "module\n\nimport TauCeti.B\n")
        fixtures.git(self.root, "add", ".")
        fixtures.git(self.root, "commit", "-qm", "root")
        self.base = fixtures.git(self.root, "rev-parse", "HEAD")
        fixtures.git(self.root, "update-ref", "refs/remotes/origin/main", self.base)
        os.environ["TAUCETI_VERIFY_BASE"] = self.base
        self.edit("A")
        result = self.verify(stage="build", lazy_build=True)
        self.assertEqual(result["status"], "success", result.get("error"))
        self.assertEqual(self.calls()[-1], "build --iofail +TauCeti +TauCeti.A +TauCeti.B AXIOMS=")

    def test_importer_of_the_root_is_an_importer_of_what_the_root_imports(self):
        self.library(A=[], B=["TauCeti"], C=["TauCeti.B"], D=[])
        fixtures.write(self.root, "TauCeti.lean", "module\n\npublic import TauCeti.A\n")
        fixtures.git(self.root, "add", ".")
        fixtures.git(self.root, "commit", "-qm", "root")
        self.base = fixtures.git(self.root, "rev-parse", "HEAD")
        fixtures.git(self.root, "update-ref", "refs/remotes/origin/main", self.base)
        os.environ["TAUCETI_VERIFY_BASE"] = self.base
        self.edit("A")
        result = self.verify(stage="build", lazy_build=True)
        self.assertEqual(result["status"], "success", result.get("error"))
        self.assertEqual(self.calls()[-1], "build --iofail +TauCeti +TauCeti.A +TauCeti.B +TauCeti.C AXIOMS=")
        graph = lazy.import_graph(self.root)
        self.assertEqual((graph["TauCeti"], graph["TauCeti.B"]), (["TauCeti.A"], ["TauCeti"]))

    def test_edit_outside_the_library_fetches_and_builds_nothing(self):
        self.library(A=[])
        fixtures.write(self.root, "README.md", "notes\n")
        result = self.verify(stage="build", lazy_build=True)
        self.assertEqual(result["status"], "success", result.get("error"))
        self.assertEqual(result["phases"]["build"]["lazy"]["targets"], 0)
        self.assertFalse((self.root / ".lake/calls").exists())

    def test_broad_scope_builds_the_whole_library_after_fetching_the_map(self):
        self.library(A=[])
        fixtures.write(self.root, "lean-toolchain", "another toolchain\n")
        result = self.verify(stage="build", lazy_build=True)
        self.assertEqual(result["status"], "success", result.get("error"))
        summary = result["phases"]["build"]["lazy"]
        self.assertEqual(summary["mode"], "full")
        self.assertEqual((summary["built"], summary["importers"]), (0, 0))
        self.assertNotIn("built_outside", summary)  # every module is in a whole-library build's set
        self.assertEqual([c.split()[0:2] for c in self.calls()], [["cache", "get"], ["build", "--iofail"]])
        self.assertEqual(self.calls()[-1], "build --iofail AXIOMS=")

    def test_unreadable_graph_builds_the_whole_library(self):
        self.library(A=[], B=["«TauCeti.A»"])
        self.edit("A")
        result = self.verify(stage="build", lazy_build=True)
        self.assertEqual(result["status"], "success", result.get("error"))
        summary = result["phases"]["build"]["lazy"]
        self.assertEqual(summary["mode"], "full")
        self.assertIn("import graph unavailable", summary["reason"])
        self.assertEqual(self.calls()[-1], "build --iofail AXIOMS=")

    def test_sparse_checkout_cannot_name_the_importers(self):
        self.library(A=[], B=["TauCeti.A"])
        fixtures.git(self.root, "update-index", "--skip-worktree", "TauCeti/B.lean")
        (self.root / "TauCeti/B.lean").unlink()
        self.edit("A")
        result = self.verify(stage="build", lazy_build=True)
        summary = result["phases"]["build"]["lazy"]
        self.assertEqual(summary["mode"], "full")
        self.assertIn("tracked sources missing", summary["reason"])

    def test_too_many_modules_for_one_command_builds_the_whole_library(self):
        self.library(A=[], B=["TauCeti.A"])
        self.edit("A")
        with patch.object(lazy, "ARGV_LIMIT", 10):
            result = self.verify(stage="build", lazy_build=True)
        self.assertEqual(result["phases"]["build"]["lazy"]["mode"], "full")
        self.assertEqual(self.calls()[-1], "build --iofail AXIOMS=")

    def test_shared_store_round_keeps_the_whole_library_build_and_fetches_nothing(self):
        self.library(A=[], B=["TauCeti.A"])
        self.edit("A")
        os.environ["TAUCETI_PR_CACHE_INSTALLED"] = "1"
        result = self.verify(stage="build", lazy_build=True)
        self.assertEqual(result["status"], "success", result.get("error"))
        self.assertEqual(result["phases"]["build"]["lazy"]["mode"], "full")
        self.assertEqual(self.calls(), ["build --iofail AXIOMS="])

    def test_deleting_an_unimported_leaf_module_fetches_and_builds_nothing(self):
        self.library(A=[], B=["TauCeti.A"], Leaf=[])
        fixtures.git(self.root, "rm", "-q", "TauCeti/Leaf.lean")
        result = self.verify(stage="build", lazy_build=True)
        self.assertEqual(result["status"], "success", result.get("error"))
        summary = result["phases"]["build"]["lazy"]
        self.assertEqual(
            (summary["mode"], summary["changed"], summary["deleted"], summary["importers"], summary["targets"]),
            ("lazy", 0, 1, 0, 0),
        )
        self.assertFalse((self.root / ".lake/calls").exists())

    def test_deleting_a_module_builds_its_surviving_transitive_importers(self):
        self.library(A=[], B=["TauCeti.A"], C=["TauCeti.B"], Z=[])
        fixtures.git(self.root, "rm", "-q", "TauCeti/A.lean")
        fixtures.git(self.root, "commit", "-qm", "delete A")
        result = self.verify(stage="build", lazy_build=True)
        self.assertEqual(result["status"], "success", result.get("error"))
        summary = result["phases"]["build"]["lazy"]
        self.assertEqual(
            (summary["mode"], summary["changed"], summary["deleted"], summary["importers"]),
            ("lazy", 0, 1, 2),
        )
        self.assertEqual(self.calls()[-1], "build --iofail +TauCeti.B +TauCeti.C AXIOMS=")

    def test_working_tree_deletion_builds_importers_while_sparse_checkout_stays_full(self):
        self.library(A=[], B=["TauCeti.A"], Z=[])
        (self.root / "TauCeti/A.lean").unlink()
        result = self.verify(stage="build", lazy_build=True)
        self.assertEqual(result["status"], "success", result.get("error"))
        self.assertEqual(result["phases"]["build"]["lazy"]["mode"], "lazy")
        self.assertEqual(self.calls()[-1], "build --iofail +TauCeti.B AXIOMS=")

        fixtures.git(self.root, "update-index", "--skip-worktree", "TauCeti/Z.lean")
        (self.root / "TauCeti/Z.lean").unlink()
        sparse = self.verify(stage="build", lazy_build=True, reuse=False)
        self.assertEqual(sparse["status"], "success", sparse.get("error"))
        self.assertEqual(sparse["phases"]["build"]["lazy"]["mode"], "full")
        self.assertIn("tracked sources missing", sparse["phases"]["build"]["lazy"]["reason"])

    def test_assume_unchanged_hidden_deletion_keeps_the_whole_library_build(self):
        self.library(A=[], B=["TauCeti.A"], C=[], Z=[])
        fixtures.git(self.root, "update-index", "--assume-unchanged", "TauCeti/A.lean")
        (self.root / "TauCeti/A.lean").unlink()

        alone = self.verify(stage="build", lazy_build=True)
        self.assertEqual(alone["status"], "success", alone.get("error"))
        self.assertEqual(alone["phases"]["build"]["lazy"]["mode"], "full")
        self.assertIn("tracked sources missing", alone["phases"]["build"]["lazy"]["reason"])
        self.assertEqual(self.calls()[-1], "build --iofail AXIOMS=")

        self.edit("Z")
        with_edit = self.verify(stage="build", lazy_build=True, reuse=False)
        self.assertEqual(with_edit["status"], "success", with_edit.get("error"))
        self.assertEqual(with_edit["phases"]["build"]["lazy"]["mode"], "full")
        self.assertIn("tracked sources missing", with_edit["phases"]["build"]["lazy"]["reason"])
        self.assertEqual(self.calls()[-1], "build --iofail AXIOMS=")

        # Even when another module is genuinely deleted (so `deleted` is non-empty), the hidden
        # deletion is not in the deletion seeds and must still trigger a full build.
        (self.root / "TauCeti/C.lean").unlink()
        with_other_delete = self.verify(stage="build", lazy_build=True, reuse=False)
        self.assertEqual(with_other_delete["status"], "success", with_other_delete.get("error"))
        self.assertEqual(with_other_delete["phases"]["build"]["lazy"]["mode"], "full")
        self.assertIn("tracked sources missing", with_other_delete["phases"]["build"]["lazy"]["reason"])
        self.assertEqual(self.calls()[-1], "build --iofail AXIOMS=")

    def test_renaming_a_module_builds_the_new_name_and_importers_of_either_name(self):
        self.library(A=[], B=["TauCeti.A"], C=["TauCeti.B"], Z=[])
        fixtures.git(self.root, "mv", "TauCeti/A.lean", "TauCeti/A2.lean")
        # Before updating B, B still imports TauCeti.A and must be built so Lake catches the dangling import.
        dangling = self.verify(stage="build", lazy_build=True)
        self.assertEqual(dangling["status"], "success", dangling.get("error"))
        summary = dangling["phases"]["build"]["lazy"]
        self.assertEqual(
            (summary["mode"], summary["changed"], summary["deleted"], summary["importers"]),
            ("lazy", 1, 1, 2),
        )
        self.assertEqual(self.calls()[-1], "build --iofail +TauCeti.A2 +TauCeti.B +TauCeti.C AXIOMS=")

        # Once B is updated to import TauCeti.A2, both names are still covered without building unrelated Z.
        fixtures.write(self.root, "TauCeti/B.lean", "module\n\nimport TauCeti.A2\n\ntheorem t : True := trivial\n")
        fixtures.git(self.root, "add", ".")
        fixtures.git(self.root, "commit", "-qm", "rename A to A2")
        clean = self.verify(stage="build", lazy_build=True)
        self.assertEqual(clean["status"], "success", clean.get("error"))
        summary = clean["phases"]["build"]["lazy"]
        self.assertEqual(
            (summary["mode"], summary["changed"], summary["deleted"], summary["importers"]),
            ("lazy", 2, 1, 1),
        )
        self.assertEqual(self.calls()[-1], "build --iofail +TauCeti.A2 +TauCeti.B +TauCeti.C AXIOMS=")

    def test_root_module_importing_a_deleted_module_is_built(self):
        self.library(A=[], B=["TauCeti"], Z=[])
        fixtures.write(self.root, "TauCeti.lean", "module\n\npublic import TauCeti.A\n")
        fixtures.git(self.root, "add", ".")
        fixtures.git(self.root, "commit", "-qm", "root")
        self.base = fixtures.git(self.root, "rev-parse", "HEAD")
        fixtures.git(self.root, "update-ref", "refs/remotes/origin/main", self.base)
        os.environ["TAUCETI_VERIFY_BASE"] = self.base
        fixtures.git(self.root, "rm", "-q", "TauCeti/A.lean")
        result = self.verify(stage="build", lazy_build=True)
        self.assertEqual(result["status"], "success", result.get("error"))
        self.assertEqual(result["phases"]["build"]["lazy"]["mode"], "lazy")
        self.assertEqual(self.calls()[-1], "build --iofail +TauCeti +TauCeti.B AXIOMS=")

    def test_deletion_with_other_full_scope_reasons_keeps_the_whole_library_build(self):
        self.library(A=[], Z=[])
        # "TauCeti/A.lean" sorts before "lean-toolchain" and "scripts/Extra.lean", so scope["reason"]
        # starts with "deleted module:"; the other change must still keep the whole-library build.
        fixtures.git(self.root, "rm", "-q", "TauCeti/A.lean")

        broad = self.verify(stage="build", lazy_build=True, policy="full-lint")
        self.assertEqual(broad["phases"]["build"]["lazy"]["mode"], "full")
        self.assertEqual(self.calls()[-1], "build --iofail AXIOMS=")

        fixtures.write(self.root, "lean-toolchain", "another toolchain\n")
        with_pin = self.verify(stage="build", lazy_build=True, reuse=False)
        self.assertEqual(with_pin["phases"]["build"]["lazy"]["mode"], "full")
        self.assertEqual(self.calls()[-1], "build --iofail AXIOMS=")
        fixtures.git(self.root, "checkout", "-q", "--", "lean-toolchain")

        fixtures.write(self.root, "scripts/Extra.lean", "def x := 1\n")
        with_script = self.verify(stage="build", lazy_build=True, reuse=False)
        self.assertEqual(with_script["phases"]["build"]["lazy"]["mode"], "full")
        self.assertEqual(self.calls()[-1], "build --iofail AXIOMS=")
        (self.root / "scripts/Extra.lean").unlink()

        (self.root / "TauCeti/A.lean").mkdir()
        with_dir = lazy.plan(self.root, verification.scope(self.root, self.base, "ordinary"))
        self.assertEqual(with_dir.mode, "full")
        (self.root / "TauCeti/A.lean").rmdir()

        (self.root / "TauCeti/A.lean").symlink_to("Missing.lean")
        with_broken_link = lazy.plan(self.root, verification.scope(self.root, self.base, "ordinary"))
        self.assertEqual(with_broken_link.mode, "full")
        (self.root / "TauCeti/A.lean").unlink()

        fixtures.git(self.root, "checkout", "-q", "HEAD", "--", "TauCeti/A.lean")
        fixtures.git(self.root, "rm", "-q", "TauCeti.lean")
        root_deleted = self.verify(stage="build", lazy_build=True, reuse=False)
        self.assertEqual(root_deleted["status"], "success", root_deleted.get("error"))
        self.assertEqual(root_deleted["phases"]["build"]["lazy"]["mode"], "full")
        self.assertEqual(self.calls()[-1], "build --iofail AXIOMS=")

        # Older TauCetiTools scopes without broad_reasons/deleted_modules fall back safely to full.
        legacy = lazy.plan(
            self.root,
            dict(mode="full", reason="deleted module: TauCeti/A.lean", modules=[], merge_base=self.base),
        )
        self.assertEqual(legacy.mode, "full")


class Fetch(Fixture):
    def setUp(self):
        super().setUp()
        self.library(A=[], B=["TauCeti.A"])
        self.edit("A")
        os.environ["LAKE_CACHE_CHALLENGE_BACKOFF"] = "0 0"
        patcher = patch.object(lazy, "TRANSFER_PAUSE_S", 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def attempts(self):
        return sum(call.startswith("cache get") for call in self.calls())

    def test_no_published_outputs_is_incomplete_and_builds_nothing(self):
        os.environ["FIXTURE_CACHE"] = "miss"
        result = self.verify(stage="build", lazy_build=True)
        self.assertEqual((result["status"], result["incomplete_reason"]), ("incomplete", "cache-miss"))
        self.assertEqual(self.attempts(), 1)
        self.assertFalse(any(call.startswith("build") for call in self.calls()))

    def test_unknown_service_names_the_configuration(self):
        os.environ["FIXTURE_CACHE"] = "service"
        result = self.verify(stage="build", lazy_build=True)
        self.assertEqual(result["incomplete_reason"], "cache-service")
        self.assertIn("tauceti-public", result["error"])

    def test_cloudflare_challenge_is_waited_out(self):
        os.environ.update(FIXTURE_CACHE="challenge", FIXTURE_CACHE_FAILS="2")
        result = self.verify(stage="build", lazy_build=True)
        self.assertEqual(result["status"], "success", result.get("error"))
        self.assertEqual(self.attempts(), 3)
        os.environ["FIXTURE_CACHE_FAILS"] = "9"
        (self.root / ".lake/calls").unlink()
        result = self.verify(stage="build", lazy_build=True, reuse=False)
        self.assertEqual((result["status"], result["incomplete_reason"]), ("incomplete", "cache-fetch"))
        self.assertEqual(self.attempts(), 3)  # the initial attempt and one per wait

    def test_transfer_failures_get_three_attempts(self):
        os.environ.update(FIXTURE_CACHE="transfer", FIXTURE_CACHE_FAILS="2")
        result = self.verify(stage="build", lazy_build=True)
        self.assertEqual(result["status"], "success", result.get("error"))
        self.assertEqual(self.attempts(), 3)
        os.environ["FIXTURE_CACHE_FAILS"] = "9"
        (self.root / ".lake/calls").unlink()
        result = self.verify(stage="build", lazy_build=True, reuse=False)
        self.assertEqual((result["status"], result["incomplete_reason"]), ("incomplete", "cache-fetch"))
        self.assertEqual(self.attempts(), 3)

    def test_modules_compiled_outside_the_set_are_recorded_not_failed(self):
        os.environ["FIXTURE_BUILT_EXTRA"] = "TauCeti.Other TauCeti.Third"
        result = self.verify(stage="build", lazy_build=True)
        self.assertEqual(result["status"], "success", result.get("error"))
        summary = result["phases"]["build"]["lazy"]
        self.assertEqual(summary["built_outside"], ["TauCeti.Other", "TauCeti.Third"])
        self.assertEqual(summary["built_outside_count"], 2)

    def test_build_log_silent_past_the_limit_is_a_stall(self):
        os.environ.update(FIXTURE_MODE="sleep", FIXTURE_SLEEP="30", TAUCETI_VERIFY_LAZY_IDLE_S="1")
        result = self.verify(stage="build", lazy_build=True)
        self.assertEqual((result["status"], result["incomplete_reason"]), ("incomplete", "stalled"))
        self.assertIn("no output for 1 s", result["error"])
        pid = int((self.root / ".lake/tool.pid").read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_lazy_and_ordinary_evidence_are_not_interchangeable(self):
        lazily = self.verify(stage="build", lazy_build=True)
        self.assertEqual(lazily["status"], "success", lazily.get("error"))
        ordinary = self.verify(stage="build")
        self.assertNotIn("reused_from", ordinary["phases"]["build"])
        self.assertNotIn("lazy", ordinary["phases"]["build"])
        self.assertNotEqual(lazily["fingerprint"], ordinary["fingerprint"])
        again = self.verify(stage="build", lazy_build=True)
        self.assertEqual(again["phases"]["build"]["reused_from"], lazily["receipt"])
        self.assertEqual(self.attempts(), 1)

    def test_cli_flag_and_environment_switch(self):
        with patch.dict(os.environ, {"TAUCETI_VERIFY_LAZY_BUILD": ""}):
            self.assertFalse(lazy.requested(False))
            self.assertTrue(lazy.requested(True))
        for value in ("1", "true", "YES", "on"):
            with patch.dict(os.environ, {"TAUCETI_VERIFY_LAZY_BUILD": value}):
                self.assertTrue(lazy.requested(False))
        flag = subprocess.run(
            [
                sys.executable,
                str(fixtures.REPO / "scripts/tauceti-verify"),
                "--stage",
                "build",
                "--json",
                "--lazy-build",
            ],
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
        )
        result = json.loads(flag.stdout)
        self.assertEqual(result["status"], "success", result.get("error"))
        self.assertEqual(result["phases"]["build"]["lazy"]["mode"], "lazy")
        self.assertEqual(self.attempts(), 1)

    def test_ordinary_verification_never_touches_the_cache(self):
        result = self.verify(stage="build")
        self.assertEqual(result["status"], "success", result.get("error"))
        self.assertEqual(self.calls(), ["build --iofail AXIOMS="])
        self.assertNotIn("lazy_build", json.loads(Path(result["inputs"]["path"]).read_text()))


class AllStages(Fixture):
    """Default verification after a lazy build: no phase may need the outputs it left unrestored.

    The fake Lake writes an `.olean` for each module it builds and audits module-system as the real
    checker does: the whole library, or only the modules `--modules` lists.
    """

    def setUp(self):
        super().setUp()
        self.library(A=[], B=["TauCeti.A"], Z=[])
        self.edit("A")
        os.environ["FIXTURE_ARTIFACTS"] = "1"
        self.audits = []
        real = Verification.command

        def command(this, phase, argv, **kwargs):
            if phase == "module-system" and os.environ.get("FIXTURE_NO_TOOLS"):
                self.audits.append(list(argv))
                return ""
            return real(this, phase, argv, **kwargs)

        patcher = patch.object(Verification, "command", command)
        patcher.start()
        self.addCleanup(patcher.stop)

    def olean(self, name):
        return (self.root / ".lake/build/lib/lean/TauCeti" / f"{name}.olean").exists()

    def test_the_unscoped_audit_fails_without_the_unrelated_outputs(self):
        self.assertEqual(self.verify(stage="build", lazy_build=True)["status"], "success")
        self.assertFalse(self.olean("Z"))
        result = self.verify(stage="module-system")
        self.assertEqual(result["status"], "failed")
        self.assertIn("no `.olean` for TauCeti.Z", Path(result["commands"][-1]["log"]).read_text())

    def test_the_audit_is_scoped_to_the_changed_modules(self):
        os.environ["FIXTURE_NO_TOOLS"] = "1"
        with patch.object(verification, "module_system_scopes", return_value=True):
            result = self.verify(stage="all", lazy_build=True)
            again = self.verify(stage="all", lazy_build=True)  # the build is reused; the audit still runs, scoped
        self.assertEqual(result["status"], "success", result.get("error"))
        self.assertIn("reused_from", again["phases"]["build"])
        self.assertEqual(again["status"], "success", again.get("error"))
        self.assertFalse(self.olean("Z"))
        self.assertEqual(len(self.audits), 2)
        for argv in self.audits:
            self.assertEqual(argv[-1], "--scoped")
            self.assertEqual(Path(argv[argv.index("--modules") + 1]).read_text(), "TauCeti.A\n")
        self.assertTrue(result["phases"]["module-system"]["scoped"])

    def test_nothing_changed_audits_an_empty_list(self):
        fixtures.git(self.root, "checkout", "-q", "--", "TauCeti/A.lean")
        os.environ["FIXTURE_NO_TOOLS"] = "1"
        with patch.object(verification, "module_system_scopes", return_value=True):
            result = self.verify(stage="all", lazy_build=True)
        self.assertEqual(result["status"], "success", result.get("error"))
        self.assertEqual(result["phases"]["build"]["lazy"]["targets"], 0)
        self.assertEqual(Path(self.audits[0][self.audits[0].index("--modules") + 1]).read_text(), "")
        self.assertEqual(self.audits[0][-1], "--scoped")

    def test_rename_and_leaf_deletion_scope_the_audit_to_surviving_changed_modules(self):
        fixtures.git(self.root, "checkout", "-q", "--", "TauCeti/A.lean")
        fixtures.git(self.root, "mv", "TauCeti/A.lean", "TauCeti/A2.lean")
        fixtures.write(self.root, "TauCeti/B.lean", "module\n\nimport TauCeti.A2\n\ntheorem t : True := trivial\n")
        os.environ["FIXTURE_NO_TOOLS"] = "1"
        with patch.object(verification, "module_system_scopes", return_value=True):
            renamed = self.verify(stage="all", lazy_build=True)
        self.assertEqual(renamed["status"], "success", renamed.get("error"))
        self.assertEqual(renamed["phases"]["build"]["lazy"]["mode"], "lazy")
        self.assertFalse(self.olean("Z"))
        self.assertEqual(self.audits[0][-1], "--scoped")
        self.assertEqual(
            Path(self.audits[0][self.audits[0].index("--modules") + 1]).read_text(),
            "TauCeti.A2\nTauCeti.B\n",
        )

        # Reset and test a pure leaf deletion: empty audit list, zero build targets.
        fixtures.git(self.root, "reset", "--hard", "-q", "HEAD")
        fixtures.git(self.root, "rm", "-q", "TauCeti/Z.lean")
        with patch.object(verification, "module_system_scopes", return_value=True):
            deleted = self.verify(stage="all", lazy_build=True)
        self.assertEqual(deleted["status"], "success", deleted.get("error"))
        self.assertEqual(deleted["phases"]["build"]["lazy"]["mode"], "lazy")
        self.assertEqual(deleted["phases"]["build"]["lazy"]["targets"], 0)
        self.assertEqual(self.audits[1][-1], "--scoped")
        self.assertEqual(Path(self.audits[1][self.audits[1].index("--modules") + 1]).read_text(), "")

    def test_tools_that_cannot_scope_the_audit_keep_the_whole_library_build(self):
        with patch.object(verification, "module_system_scopes", return_value=False):
            result = self.verify(stage="all", lazy_build=True)
        self.assertEqual(result["status"], "success", result.get("error"))
        summary = result["phases"]["build"]["lazy"]
        self.assertEqual(summary["mode"], "full")
        self.assertIn("cannot scope the module-system audit", summary["reason"])
        self.assertTrue(self.olean("Z"))
        self.assertNotIn("scoped", result["phases"]["module-system"])
        audit = next(c for c in result["commands"] if c["phase"] == "module-system")
        self.assertNotIn("--scoped", audit["argv"])

    def test_a_narrow_build_is_not_reused_by_a_run_that_needs_the_whole_library(self):
        with patch.object(verification, "module_system_scopes", return_value=False):
            first = self.verify(stage="build", lazy_build=True)
            self.assertEqual(first["phases"]["build"]["lazy"]["mode"], "lazy")
            self.assertFalse(self.olean("Z"))
            second = self.verify(stage="all", lazy_build=True)
        self.assertEqual(second["status"], "success", second.get("error"))
        self.assertNotIn("reused_from", second["phases"]["build"])
        self.assertEqual(second["phases"]["build"]["lazy"]["mode"], "full")
        self.assertTrue(self.olean("Z"))
        self.assertNotEqual(first["fingerprint"], second["fingerprint"])
        bound = [json.loads(Path(r["inputs"]["path"]).read_text())["lazy_build"] for r in (first, second)]
        self.assertEqual([entry["mode"] for entry in bound], ["lazy", "full"])
        self.assertNotEqual(bound[0]["targets"], bound[1]["targets"])

    def test_a_narrow_build_is_reused_when_the_audit_can_be_scoped(self):
        os.environ["FIXTURE_NO_TOOLS"] = "1"
        with patch.object(verification, "module_system_scopes", return_value=True):
            first = self.verify(stage="build", lazy_build=True)
            second = self.verify(stage="all", lazy_build=True)
        self.assertEqual(second["status"], "success", second.get("error"))
        self.assertEqual(second["phases"]["build"]["reused_from"], first["receipt"])
        self.assertEqual(second["fingerprint"], first["fingerprint"])
        self.assertFalse(self.olean("Z"))
        self.assertEqual(self.audits[0][-1], "--scoped")

    def interrupted_before_axioms(self, patched):
        """An all-stage lazy verification interrupted after the build, before the axioms command is recorded."""
        os.environ["FIXTURE_NO_TOOLS"] = "1"
        with patch.object(verification, "module_system_scopes", return_value=True), patched:
            result = self.verify(stage="all", lazy_build=True)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["phases"]["build"]["status"], "success")
        self.assertEqual(result["phases"]["build"]["lazy"]["built"], 2)
        self.assertNotIn("lazy", result["phases"]["axioms"])
        self.assertEqual([c["phase"] for c in result["commands"]].count("axioms"), 0)
        return result

    def test_a_source_edit_before_the_next_phase_keeps_the_incomplete_result(self):
        original = Verification.phase_commands

        def phase_commands(this, phase, modules):
            commands = original(this, phase, modules)
            if phase == "axioms":
                path = self.root / "TauCeti/A.lean"
                path.write_text(path.read_text() + "\n-- concurrent edit\n")
                this.last_watch = float("-inf")
            return commands

        result = self.interrupted_before_axioms(patch.object(Verification, "phase_commands", phase_commands))
        self.assertIn("mutated during execution", result["error"])

    def test_sigterm_before_the_next_phase_keeps_the_incomplete_result(self):
        real = verification.report_runtime

        def report_runtime(*args, **kwargs):
            if kwargs.get("verification_phase") == "axioms":
                os.kill(os.getpid(), signal.SIGTERM)
            return real(*args, **kwargs)

        result = self.interrupted_before_axioms(patch.object(verification, "report_runtime", report_runtime))
        self.assertEqual(result["incomplete_reason"], "signal")

    def test_only_the_build_is_watched_for_a_stalled_download(self):
        os.environ["FIXTURE_NO_TOOLS"] = "1"
        limits = {}
        outer = Verification.command

        def command(this, phase, argv, **kwargs):
            limits.setdefault(phase, set()).add(kwargs.get("idle"))
            return outer(this, phase, argv, **kwargs)

        with (
            patch.object(Verification, "command", command),
            patch.object(verification, "module_system_scopes", return_value=True),
        ):
            result = self.verify(stage="all", lazy_build=True)
        self.assertEqual(result["status"], "success", result.get("error"))
        self.assertEqual(limits["build"], {lazy.idle_limit()})
        self.assertIsNotNone(lazy.idle_limit())
        for phase in ("shim-expiry", "axioms", "module-system", "lint"):
            self.assertEqual(limits.get(phase, {None}), {None}, phase)

    def test_installed_tools_scope_the_audit_or_the_build_is_whole(self):
        result = self.verify(stage="all", lazy_build=True)
        self.assertEqual(result["status"], "success", result.get("error"))
        if verification.module_system_scopes():
            self.assertEqual(result["phases"]["build"]["lazy"]["mode"], "lazy")
            self.assertFalse(self.olean("Z"))
            self.assertTrue(result["phases"]["module-system"]["scoped"])
        else:
            self.assertEqual(result["phases"]["build"]["lazy"]["mode"], "full")
            self.assertTrue(self.olean("Z"))


if __name__ == "__main__":
    unittest.main()
