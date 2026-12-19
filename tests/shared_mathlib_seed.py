"""Seeding a worker's Lake store with the shared Mathlib build, so Lake restores instead of saving."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tauceti_worker import shared_mathlib as s

KEY = "a" * 64


def module(build, package_rel, dep, outputs, *, bad_sidecar=False):
    """Write one module's outputs, .hash sidecars and trace under a package build directory."""
    lib = build / "lib" / "lean"
    trace = lib / (package_rel + ".trace")
    trace.parent.mkdir(parents=True, exist_ok=True)
    for name in s._seed_descriptions(outputs):
        digest, extension = name.split(".", 1)
        root = lib if extension in s._SEED_LIBRARY else build / "ir"
        target = root / (package_rel + "." + extension)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"content of " + name.encode())
        Path(str(target) + ".hash").write_text((digest.lstrip("0") if not bad_sidecar else "0") + "\n")
    trace.write_text(json.dumps(dict(schemaVersion="2025-09-10", depHash=dep, outputs=outputs)))


MATHLIB = {
    "m": True,
    "o": ["455ebc5eefad6ea3.olean", "652a8246c40bd81c.olean.server", "0b40d9aace1b7132.olean.private"],
    "i": "75c7b6cdae963361.ilean",
    "rs": "40f7cae81b499b5e.ir.sig",
    "r": "031ec7cdf5568d5d.ir",
    "c": "b9f0bb02bc05043f.c",
}
BATTERIES = {"m": True, "o": ["1111111111111111.olean"], "i": "2222222222222222.ilean"}


class SeedLakeStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.cwd = root / "checkout"
        self.layout = root / "pool" / "v4"
        self.entry = self.layout / "entries" / KEY
        self.store = root / "lake"
        self.env = {"LAKE_CACHE_DIR": str(self.store), "LAKE_ARTIFACT_CACHE": "1"}
        module(self.entry / "build" / "mathlib", "Mathlib/Algebra/Basic", "fa51b4cd2aa99648", MATHLIB)
        module(self.entry / "build" / "batteries", "Batteries/Data/List", "0123456789abcdef", BATTERIES)
        (self.entry / "ready.json").write_text(json.dumps(dict(key=KEY)))
        meta = self.cwd / ".lake" / "tauceti-mathlib"
        meta.mkdir(parents=True)
        (meta / "view.json").write_text(
            json.dumps(dict(key=KEY, layout=str(self.layout), packages=["mathlib", "batteries"]))
        )

    def seed(self, env=None):
        return s.seed_lake_store(self.cwd, self.env if env is None else env)

    def mapping(self, package, key):
        return json.loads((self.store / "outputs" / package / f"{key}.json").read_text())

    def test_seeds_mappings_and_links_to_the_published_files(self):
        report = self.seed()
        self.assertEqual((report["modules"], report["mappings"], report["links"]), (2, 2, 9))
        self.assertEqual(
            self.mapping("mathlib", "fa51b4cd2aa99648"),
            dict(schemaVersion="2026-02-25", service=None, data=MATHLIB),
        )
        self.mapping("batteries", "0123456789abcdef")
        link = self.store / "artifacts" / "0b40d9aace1b7132.olean.private"
        self.assertTrue(link.is_symlink())
        self.assertEqual(
            Path(os.readlink(link)), self.entry / "build/mathlib/lib/lean/Mathlib/Algebra/Basic.olean.private"
        )
        c_link = self.store / "artifacts" / "b9f0bb02bc05043f.c"
        self.assertEqual(Path(os.readlink(c_link)), self.entry / "build/mathlib/ir/Mathlib/Algebra/Basic.c")
        self.assertEqual([p.name for p in (self.store / "artifacts").iterdir() if p.name.startswith(".")], [])

    def test_second_run_is_skipped_and_a_missing_link_is_repaired(self):
        self.seed()
        self.assertEqual(self.seed(), dict(skipped=True, key=KEY))
        link = self.store / "artifacts" / "1111111111111111.olean"
        link.unlink()
        report = self.seed()
        self.assertEqual((report["mappings"], report["links"]), (0, 1))
        self.assertTrue(link.is_symlink())

    def test_existing_store_entries_are_never_replaced(self):
        artifacts = self.store / "artifacts"
        artifacts.mkdir(parents=True)
        local = artifacts / "455ebc5eefad6ea3.olean"
        local.write_bytes(b"Lake's own copy")
        out = self.store / "outputs" / "mathlib"
        out.mkdir(parents=True)
        (out / "fa51b4cd2aa99648.json").write_text('{"mine": true}')
        report = self.seed()
        self.assertEqual(report["links"], 8)
        self.assertFalse(local.is_symlink())
        self.assertEqual(local.read_bytes(), b"Lake's own copy")
        self.assertEqual(self.mapping("mathlib", "fa51b4cd2aa99648"), {"mine": True})

    def test_module_whose_sidecar_disagrees_is_not_seeded(self):
        module(self.entry / "build" / "mathlib", "Mathlib/Bad", "fedcba9876543210", BATTERIES, bad_sidecar=True)
        report = self.seed()
        self.assertEqual(report["modules"], 2)
        self.assertFalse((self.store / "outputs/mathlib/fedcba9876543210.json").exists())

    def test_nothing_without_a_view_a_store_or_the_artifact_cache(self):
        self.assertIsNone(self.seed({"LAKE_ARTIFACT_CACHE": "1"}))
        self.assertIsNone(self.seed({**self.env, "LAKE_ARTIFACT_CACHE": "0"}))
        (self.cwd / ".lake/tauceti-mathlib/view.json").unlink()
        self.assertIsNone(self.seed())
        self.assertFalse(self.store.exists())

    def test_failure_is_logged_and_does_not_raise(self):
        (self.entry / "ready.json").write_text("{not json")
        self.store.write_text("a file where the store directory should be")
        self.assertIsNone(self.seed())

    def test_preparation_seeds_before_fetching(self):
        from tauceti_worker import agents

        calls = []
        with (
            patch.object(s, "seed_lake_store", side_effect=lambda *a: calls.append("seed")),
            patch.object(agents, "warm_host_build_caches", side_effect=lambda *a, **k: calls.append("warm")),
        ):
            try:
                agents.prepare_host_build_caches(self.cwd, dict(self.env), Path(self.tmp.name) / "logs")
            except Exception:
                pass  # the fixture has no cache pool; only the order matters
        self.assertEqual(calls[:1], ["seed"])


if __name__ == "__main__":
    unittest.main()
