"""Seeding a worker's Lake store with the shared Mathlib build, so Lake restores instead of saving."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import json
import os
import shutil
import stat
import subprocess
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
    KEY_B = "b" * 64

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = self.root = Path(self.tmp.name)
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

    def test_seeds_mappings_and_private_copies_of_the_published_files(self):
        report = self.seed()
        self.assertEqual((report["modules"], report["mappings"], report["links"]), (2, 2, 9))
        self.assertEqual(
            self.mapping("mathlib", "fa51b4cd2aa99648"),
            dict(schemaVersion="2026-02-25", service=None, data=MATHLIB),
        )
        self.mapping("batteries", "0123456789abcdef")
        for name, source in (
            ("0b40d9aace1b7132.olean.private", "build/mathlib/lib/lean/Mathlib/Algebra/Basic.olean.private"),
            ("b9f0bb02bc05043f.c", "build/mathlib/ir/Mathlib/Algebra/Basic.c"),
        ):
            copy = self.store / "artifacts" / name
            published = self.entry / source
            self.assertTrue(copy.is_file() and not copy.is_symlink())
            self.assertEqual(copy.read_bytes(), published.read_bytes())
            self.assertNotEqual(copy.stat().st_ino, published.stat().st_ino)
            self.assertEqual(published.stat().st_nlink, 1)
            self.assertEqual(copy.stat().st_mode & 0o777, published.stat().st_mode & 0o777)
        self.assertEqual([p.name for p in (self.store / "artifacts").iterdir() if p.name.startswith(".")], [])

    def test_second_run_is_skipped_and_a_missing_copy_is_repaired(self):
        self.seed()
        self.assertEqual(self.seed(), dict(skipped=True, key=KEY))
        copy = self.store / "artifacts" / "1111111111111111.olean"
        copy.unlink()
        report = self.seed()
        self.assertEqual((report["mappings"], report["links"]), (0, 1))
        self.assertTrue(copy.is_file() and not copy.is_symlink())

    def test_symlinks_from_the_first_version_are_replaced_by_copies(self):
        artifacts = self.store / "artifacts"
        artifacts.mkdir(parents=True)
        published = self.entry / "build/batteries/lib/lean/Batteries/Data/List.olean"
        live = artifacts / "1111111111111111.olean"
        live.symlink_to(published)
        dangling = artifacts / "2222222222222222.ilean"
        dangling.symlink_to(self.layout / "entries" / ("b" * 64) / "gone.ilean")
        self.seed()
        for path in (live, dangling):
            self.assertTrue(path.is_file() and not path.is_symlink(), path)
        self.assertEqual(live.read_bytes(), published.read_bytes())
        # A repeat preparation does not skip while a seeded artifact is a symlink again.
        live.unlink()
        live.symlink_to(published)
        self.assertNotEqual(self.seed(), dict(skipped=True, key=KEY))
        self.assertFalse(live.is_symlink())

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

    def publish(self, key):
        entry = self.layout / "entries" / key
        module(entry / "build" / "mathlib", "Mathlib/Algebra/Basic", "fa51b4cd2aa99648", MATHLIB)
        module(entry / "build" / "batteries", "Batteries/Data/List", "0123456789abcdef", BATTERIES)
        (entry / "ready.json").write_text(json.dumps(dict(key=key)))
        return entry

    def use(self, key):
        (self.cwd / ".lake/tauceti-mathlib/view.json").write_text(
            json.dumps(dict(key=key, layout=str(self.layout), packages=["mathlib", "batteries"]))
        )

    def bwrap_pool_read_only(self, code, *args):
        """Run Python `code` in bwrap with the pool read-only, as every view mounts it."""
        pool = str(self.layout.parent)
        return subprocess.run(
            ["bwrap", "--dev-bind", "/", "/", "--ro-bind", pool, pool, "--", "python3", "-c", code, *map(str, args)],
            capture_output=True,
            text=True,
        )

    def test_p1_evicting_the_older_entry_keeps_the_current_rounds_artifacts(self):
        self.seed()  # a round on entry A (KEY)
        entry_b = self.publish(self.KEY_B)
        self.use(self.KEY_B)
        self.seed()  # a later round on entry B
        artifact = self.store / "artifacts" / "1111111111111111.olean"
        with s.key_lock(self.layout, self.KEY_B, exclusive=False):  # B's round holds its lease
            s.collect(self.layout.parent, max_age=0)
            self.assertFalse(self.entry.exists(), "entry A is collected")
            self.assertTrue((entry_b / "build/batteries/lib/lean/Batteries/Data/List.olean").exists())
            self.assertTrue(artifact.exists(), "B's seeded artifact survives A's eviction")
            self.assertTrue(stat.S_ISREG(artifact.lstat().st_mode))
            (self.store / "artifacts" / "build-file").write_bytes(b"rebuilt")
            lake_save_existing(artifact)  # Lake's save of a rebuilt module with the same output
        self.assertEqual(self.seed(), dict(skipped=True, key=self.KEY_B))

    def test_p1_dangling_symlink_from_the_first_version_is_repaired(self):
        artifact = self.store / "artifacts" / "1111111111111111.olean"
        artifact.parent.mkdir(parents=True)
        artifact.symlink_to(self.entry / "build/batteries/lib/lean/Batteries/Data/List.olean")
        s.collect(self.layout.parent, max_age=0)
        self.assertTrue(artifact.is_symlink() and not artifact.exists())
        entry_b = self.publish(self.KEY_B)
        self.use(self.KEY_B)
        self.seed()
        self.assertTrue(artifact.is_file() and not artifact.is_symlink())
        self.assertEqual(
            artifact.read_bytes(), (entry_b / "build/batteries/lib/lean/Batteries/Data/List.olean").read_bytes()
        )

    @unittest.skipUnless(shutil.which("bwrap"), "needs bubblewrap")
    def test_p2_lake_save_chmod_succeeds_while_the_pool_is_read_only(self):
        published = self.entry / "build/mathlib/ir/Mathlib/Algebra/Basic.c"
        # The reviewer's reproduction: chmod through a symlink into the read-only pool fails.
        symlink = self.root / "old-style-symlink.c"
        symlink.symlink_to(published)
        old = self.bwrap_pool_read_only("import os, sys; os.chmod(sys.argv[1], 0o444)", symlink)
        self.assertNotEqual(old.returncode, 0)
        self.assertIn("Read-only file system", old.stderr)

        self.seed()
        artifact = self.store / "artifacts" / "b9f0bb02bc05043f.c"
        # A rebuild with changed inputs and an unchanged .c hash: the cache path already exists
        # and Lake's save chmods it.
        result = self.bwrap_pool_read_only(
            "import os, sys\nassert os.path.exists(sys.argv[1])\nos.chmod(sys.argv[1], 0o444)\n", artifact
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(artifact.stat().st_mode & 0o777, 0o444)
        self.assertNotEqual(published.stat().st_mode & 0o777, 0o444)
        # Hard-linking a seeded copy into the build directory, as a restore does, leaves the
        # published file's link count alone, which its ready.json inventory requires.
        self.assertEqual(published.stat().st_nlink, 1)


def lake_save_existing(cache_file):
    """The filesystem steps of Lake's `Cache.saveArtifact` for a binary artifact (v4.37.0).

    Unless the cache path exists it is hard-linked from the build file, falling back to a copy;
    an `alreadyExists` error from the link is ignored as a creator race. Then the cache path is
    chmodded unconditionally. Raises OSError where Lake's save would fail.
    """
    if not cache_file.exists():
        try:
            os.link(cache_file.parent / "build-file", cache_file)
        except FileExistsError:
            pass
        except OSError:
            shutil.copyfile(cache_file.parent / "build-file", cache_file)
    os.chmod(cache_file, 0o444)


if __name__ == "__main__":
    unittest.main()
