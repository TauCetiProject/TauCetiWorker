"""Native Lake cache restoration and safe publication; real Lean fixtures are tiny and offline."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tauceti_worker import cache_storage
from tauceti_worker import expanded_cache as cache
from tauceti_worker.runtime_status import atomic_json


class Cache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.pool = self.root / "pool"
        # Never let a default root reach the host's real pool, Mathlib pool, home or activity store.
        isolation = patch.dict(
            os.environ,
            {
                "TAUCETI_BUILD_CACHE_ROOT": str(self.pool),
                "TAUCETI_ACTIVITY_DIR": str(self.root / "activity"),
                "TAUCETI_SHARED_MATHLIB_ROOT": str(self.root / "mathlib-builds"),
                "HOME": str(self.root / "home"),
                # Toolchains stay readable (elan resolves them from ELAN_HOME, not HOME).
                "ELAN_HOME": os.environ.get("ELAN_HOME") or str(Path(pwd.getpwuid(os.getuid()).pw_dir) / ".elan"),
            },
        )
        isolation.start()
        self.addCleanup(isolation.stop)
        assert cache.root() == self.pool, "unisolated test"
        cache_storage.initialize(self.pool)

    def test_shared_preparation_fetches_before_hydration_finishes(self):
        from tauceti_worker.agents import prepare_host_build_caches

        events = []
        env = dict(LAKE_CACHE_DIR=str(self.root / "private"))
        warm_env = dict(env, LAKE_CACHE_DIR=str(self.root / "downloads"))

        @contextlib.contextmanager
        def preparation(cwd, environment, *, refetch, report=None):
            self.assertEqual(cwd, self.root)
            self.assertIs(environment, env)
            events.append("prepare")
            yield warm_env
            events.append("hydrate")

        def warm(cwd, environment, logdir, *, report=None, runner=None):
            self.assertIs(environment, warm_env)
            events.append("fetch")

        with (
            patch.object(cache, "preparation", preparation),
            patch("tauceti_worker.agents.warm_host_build_caches", side_effect=warm),
        ):
            prepare_host_build_caches(self.root, env, self.root / "logs")
        self.assertEqual(events, ["prepare", "fetch", "hydrate"])

    def test_reject_unsafe_and_incomplete_descriptions(self):
        for data in [{}, {"o": ["../../foreign"], "i": "a" * 16 + ".ilean"}, {"o": ["a" * 16 + ".olean"]}]:
            with self.assertRaises(ValueError):
                cache.descriptions(data)

    def test_hydration_uses_shared_inodes_and_private_metadata(self):
        entry = self.pool / "entries" / ("a" * 16)
        entry.mkdir(parents=True)
        data = dict(o=["b" * 16 + ".olean"], i="c" * 16 + ".ilean", m=False)
        for name in cache.descriptions(data):
            (entry / name).write_bytes(b"cached")
        atomic_json(entry / "entry.json", dict(data=data))
        for n in (1, 2):
            cache.hydrate(entry, self.root / str(n), "d" * 16)
        artifact = data["o"][0]
        self.assertEqual(
            (self.root / "1/artifacts" / artifact).stat().st_ino, (self.root / "2/artifacts" / artifact).stat().st_ino
        )
        one = self.root / "1/outputs/TauCeti" / ("d" * 16 + ".json")
        two = self.root / "2/outputs/TauCeti" / ("d" * 16 + ".json")
        self.assertNotEqual(one.stat().st_ino, two.stat().st_ino)
        before = two.stat().st_mtime_ns
        with patch.object(cache, "atomic_json", side_effect=AssertionError("rewrote warm metadata")):
            cache.hydrate(entry, self.root / "2", "d" * 16)
        self.assertEqual(two.stat().st_mtime_ns, before)
        one.write_text("{}")
        self.assertEqual(json.loads(two.read_text())["data"], data)
        # A later preparation must repair mutable metadata and deleted artifacts.
        (self.root / "1/artifacts" / artifact).unlink()
        cache.hydrate(entry, self.root / "1", "d" * 16)
        self.assertEqual(json.loads(one.read_text())["data"], data)
        self.assertEqual((self.root / "1/artifacts" / artifact).read_bytes(), b"cached")

    def test_remembered_json_is_reread_whenever_the_file_changes(self):
        private = self.root / "private"
        path = private / "outputs/TauCeti" / ("d" * 16 + ".json")
        atomic_json(path, dict(data="old"))
        os.utime(path, (1, 1))  # Long before this pass: not racy.
        first = cache.Remembered(private)
        self.assertEqual(first.read(path), dict(data="old"))
        first.save()
        again = cache.Remembered(private)
        with patch.object(cache, "read_json", side_effect=AssertionError("re-read an unchanged file")):
            self.assertEqual(again.read(path), dict(data="old"))
        # A damaged index (still valid JSON, same length) is ignored, not trusted.
        index = private / cache.Remembered.NAME
        index.write_bytes(index.read_bytes().replace(b'"old"', b'"bad"'))
        self.assertEqual(json.loads(index.read_text())["rows"][str(path)][1], dict(data="bad"))
        self.assertEqual(cache.Remembered(private).read(path), dict(data="old"))
        # Rewritten in place with the same size: the mtime differs, so it is read again.
        path.write_text(path.read_text().replace("old", "new"))
        os.utime(path, (2, 2))
        self.assertEqual(again.read(path)["data"], "new")
        # Replaced by a rename (a new inode), even with the old mtime.
        atomic_json(path, dict(data="ren"))
        os.utime(path, (2, 2))
        self.assertEqual(again.read(path)["data"], "ren")
        # Just written: not remembered, so a same-tick rewrite cannot hide.
        atomic_json(path, dict(data="hot"))
        again.read(path)
        self.assertNotIn(str(path), again.used)
        path.unlink()
        self.assertEqual(again.read(path), {})

    def test_remembered_entries_ignore_the_reuse_clock_but_not_replacement(self):
        entry = self.pool / "entries" / ("a" * 16)
        entry.mkdir(parents=True)
        data = dict(o=["b" * 16 + ".olean"], i="c" * 16 + ".ilean", m=False)
        for name in cache.descriptions(data):
            (entry / name).write_bytes(b"cached")
        atomic_json(entry / "entry.json", dict(data=data))
        private = self.root / "private"
        remembered = cache.Remembered(private)
        cache.hydrate(entry, private, "d" * 16, remembered=remembered)
        os.utime(entry / "entry.json", (5, 5))  # The pool's reuse clock moves every round.
        remembered.save()
        later = cache.Remembered(private)
        with patch.object(cache, "read_json", wraps=cache.read_json) as reads:
            cache.hydrate(entry, private, "d" * 16, remembered=later, private_mappings={})
        self.assertNotIn(entry / "entry.json", [call.args[0] for call in reads.call_args_list])
        # Re-expansion replaces the entry: the new one is read.
        other = dict(data, i="e" * 16 + ".ilean")
        (entry / other["i"]).write_bytes(b"cached")
        atomic_json(entry / "entry.json", dict(data=other))
        cache.hydrate(entry, private, "d" * 16, remembered=later, private_mappings={})
        mapping = json.loads((private / "outputs/TauCeti" / ("d" * 16 + ".json")).read_text())
        self.assertEqual(mapping["data"], other)
        # Damaged payloads are still found: hydration still checks every name.
        (entry / other["i"]).unlink()
        with self.assertRaisesRegex(ValueError, "incomplete"):
            cache.hydrate(entry, private, "d" * 16, remembered=later, private_mappings={})

    def _entry(self, key, **change):
        data = dict(o=[key[0] * 15 + "1.olean"], i=key[0] * 15 + "2.ilean", m=False) | change
        entry = self.pool / "entries" / key
        entry.mkdir(parents=True)
        for name in cache.descriptions(data):
            (entry / name).write_bytes(b"cached")
        atomic_json(entry / "entry.json", dict(data=data))
        return entry, data

    def test_listing_restores_deleted_private_artifacts_and_follows_links(self):
        entry, data = self._entry("a" * 16)
        private = self.root / "private"
        cache.hydrate(entry, private, "d" * 16)
        olean, ilean = (private / "artifacts" / name for name in cache.descriptions(data))
        olean.unlink()  # an agent or the pruner deleted it since
        kept = self.root / "elsewhere"
        ilean.rename(kept)
        ilean.symlink_to(kept)  # a link to a file counts as present, as before
        report = {}
        listing = cache.Listing(private / "artifacts")
        cache.hydrate(entry, private, "d" * 16, listing=listing, report=report)
        self.assertEqual(report["installed_artifacts"], 1)
        self.assertEqual(olean.stat().st_ino, (entry / olean.name).stat().st_ino)
        self.assertTrue(ilean.is_symlink())
        ilean.unlink()
        ilean.symlink_to(self.root / "gone")  # dangling: absent, and the existing name is kept
        cache.hydrate(entry, private, "d" * 16, listing=cache.Listing(private / "artifacts"))
        self.assertTrue(ilean.is_symlink())

    def test_hydration_refuses_an_entry_whose_output_is_not_a_regular_file(self):
        entry, data = self._entry("a" * 16)
        name = cache.descriptions(data)[0]
        (entry / name).rename(self.root / "moved")
        (entry / name).symlink_to(self.root / "moved")
        with self.assertRaisesRegex(ValueError, "incomplete"):
            cache.hydrate(entry, self.root / "private", "d" * 16)

    def test_deferred_mappings_are_written_once_or_kept_raw(self):
        download, private = self.root / "download", self.root / "private"
        folder = download / "outputs/TauCeti"
        raw = {key * 16: dict(data="a" * 16 + ".ltar") for key in "def"}
        for key, row in raw.items():
            atomic_json(folder / (key + ".json"), row)
        # `f` is malformed here: it is repaired like a missing one.
        atomic_json(private / "outputs/TauCeti" / ("f" * 16 + ".json"), dict(data=dict(o="../x", i=1)))
        known, deferred = {}, {}
        cache.transfer(download, private, private_mappings=known, deferred=deferred)
        self.assertEqual(deferred, raw)
        self.assertFalse((private / "outputs/TauCeti" / ("d" * 16 + ".json")).exists())
        entry, data = self._entry("a" * 16)
        cache.hydrate(entry, private, "d" * 16, private_mappings=known)
        cache.write_deferred(private, deferred, known)
        read = lambda key: json.loads((private / "outputs/TauCeti" / (key * 16 + ".json")).read_text())  # noqa: E731
        self.assertEqual(read("d")["data"], data)
        self.assertEqual([read("e"), read("f")], [raw["e" * 16], raw["f" * 16]])
        self.assertEqual(deferred, {})

    def test_failed_expansion_still_keeps_the_raw_downloads(self):
        private = self.root / "private"
        env = dict(os.environ, LAKE_CACHE_DIR=str(private))
        archive = "a" * 16 + ".ltar"
        with (
            patch.object(cache, "expand", side_effect=cache.Unavailable("stopped")),
            self.assertRaisesRegex(cache.Unavailable, "stopped"),
            cache.preparation(self.root, env) as warm,
        ):
            download = Path(warm["LAKE_CACHE_DIR"])
            atomic_json(download / "outputs/TauCeti" / ("d" * 16 + ".json"), dict(data=archive))
            (download / "artifacts").mkdir(exist_ok=True)
            (download / "artifacts" / archive).write_bytes(b"archive")
        self.assertEqual(
            json.loads((private / "outputs/TauCeti" / ("d" * 16 + ".json")).read_text()), dict(data=archive)
        )
        self.assertTrue((private / "artifacts" / archive).is_file())

    RAW = dict(data="a" * 16 + ".ltar")

    def _raw_mapping_survives(self, error):
        """Run a preparation that fetched one raw mapping and then fails with `error`."""
        private = self.root / "private"
        env = dict(os.environ, LAKE_CACHE_DIR=str(private))
        with self.assertRaises(error), cache.preparation(self.root, env) as warm:
            atomic_json(Path(warm["LAKE_CACHE_DIR"]) / "outputs/TauCeti" / ("d" * 16 + ".json"), self.RAW)
        mapping = private / "outputs/TauCeti" / ("d" * 16 + ".json")
        self.assertEqual(json.loads(mapping.read_text()), self.RAW)

    def test_a_transfer_failing_after_deferral_keeps_the_raw_mappings(self):
        real = cache.transfer

        def full_disk(*args, **options):
            real(*args, **options)
            self.assertEqual(options["deferred"], {"d" * 16: self.RAW})
            raise OSError(28, "No space left on device")

        with patch.object(cache, "transfer", full_disk):
            self._raw_mapping_survives(cache.Unavailable)

    def test_a_failure_publishing_revision_maps_keeps_the_raw_mappings(self):
        real_transfer, real_link, over = cache.transfer, cache.link, []

        def transfer(download, *args, **options):
            real_transfer(download, *args, **options)
            (download / "revisions/TauCeti").mkdir(parents=True, exist_ok=True)
            (download / "revisions/TauCeti" / ("e" * 40 + ".jsonl")).write_text("x")
            over.append(True)

        def link(*args):
            if over:
                raise cache.SharedLinkUnavailable("no links")  # not an OSError
            return real_link(*args)

        with patch.object(cache, "transfer", transfer), patch.object(cache, "link", link):
            self._raw_mapping_survives(cache.SharedLinkUnavailable)

    def test_a_round_stopped_during_expansion_keeps_the_raw_mappings(self):
        with patch.object(cache, "expand", side_effect=SystemExit(143)):  # SIGTERM
            self._raw_mapping_survives(SystemExit)

    def test_a_failed_expansion_keeps_an_expanded_mapping_written_meanwhile(self):
        private = self.root / "private"
        mapping = private / "outputs/TauCeti" / ("d" * 16 + ".json")
        expanded = dict(data=dict(o=["b" * 16 + ".olean"], i="c" * 16 + ".ilean", m=False))

        def expand(*args, **options):
            atomic_json(mapping, expanded)  # another worker on this store, or the agent's Lake
            raise cache.Unavailable("stopped")

        with (
            patch.object(cache, "expand", expand),
            self.assertRaisesRegex(cache.Unavailable, "stopped"),
            cache.preparation(self.root, dict(os.environ, LAKE_CACHE_DIR=str(private))) as warm,
        ):
            atomic_json(Path(warm["LAKE_CACHE_DIR"]) / "outputs/TauCeti" / mapping.name, self.RAW)
        self.assertEqual(json.loads(mapping.read_text()), expanded)

    def test_transfer_records_new_archives_and_passes_by_existing_ones_being_written(self):
        from tauceti_worker.canonical_store import Guard

        download, private = self.root / "download", self.root / "private"
        archive = download / "artifacts" / self.RAW["data"]
        archive.parent.mkdir(parents=True)
        archive.write_bytes(b"archive")
        info = archive.stat()
        busy = dict(manifest={"d" * 16: self.RAW}, guard=Guard(writable={(info.st_dev, info.st_ino)}))
        with patch.object(Guard, "rescan"), self.assertRaises(cache.LinkDeferred):
            cache.transfer(download, private, **busy)
        listing = cache.Listing(private / "artifacts")
        cache.transfer(download, private, manifest=busy["manifest"], listing=listing)
        self.assertEqual(listing.names, {archive.name})
        with patch.object(Guard, "rescan"):
            cache.transfer(download, private, **busy)  # the name exists: its source is not looked at

    def test_a_raw_mapping_that_cannot_be_written_fails_the_preparation(self):
        private = self.root / "private"
        env = dict(os.environ, LAKE_CACHE_DIR=str(private))
        with (
            patch.object(cache, "expand"),  # hydrates nothing: the mapping stays deferred
            patch.object(cache, "write_mapping", side_effect=OSError(28, "No space left on device")),
            self.assertRaisesRegex(cache.Unavailable, "No space left"),
            cache.preparation(self.root, env) as warm,
        ):
            atomic_json(Path(warm["LAKE_CACHE_DIR"]) / "outputs/TauCeti" / ("d" * 16 + ".json"), self.RAW)

    def test_an_unusable_artifacts_directory_is_reported_as_before(self):
        private = self.root / "private"
        private.mkdir()
        (private / "artifacts").write_text("not a directory")
        env = dict(os.environ, LAKE_CACHE_DIR=str(private))

        def fetch(warm):
            download = Path(warm["LAKE_CACHE_DIR"])
            atomic_json(download / "outputs/TauCeti" / ("d" * 16 + ".json"), self.RAW)
            (download / "artifacts").mkdir(exist_ok=True)
            (download / "artifacts" / self.RAW["data"]).write_bytes(b"archive")

        with self.assertRaises(cache.Unavailable), cache.preparation(self.root, env) as warm:
            fetch(warm)
        with self.assertRaisesRegex(RuntimeError, "the fetch failed"), cache.preparation(self.root, env) as warm:
            fetch(warm)
            raise RuntimeError("the fetch failed")

    def test_artifacts_deleted_during_hydration_are_restored(self):
        private, download = self.root / "private", self.root / "download"
        manifest = {}
        for key in "ab":
            self._entry(key * 16, l=key * 16 + ".ltar")
            manifest[key * 16] = dict(data=key * 16 + ".ltar")
        options = dict(manifest=manifest, private_mappings={})
        real = cache.hydrate
        calls = []

        def hydrate(*args, **options):
            real(*args, **options)
            calls.append(args[0].name)
            if len(calls) == 2:
                victim.unlink()  # the agent, or another worker on a shared store

        # Linked by this very pass, listed before it, and an archive.
        for name in ("a" * 15 + "1.olean", "a" * 15 + "1.olean", "a" * 16 + ".ltar"):
            victim = private / "artifacts" / name
            calls.clear()
            report = dict(hits=0, expanded=0)
            with patch.object(cache, "hydrate", hydrate):
                cache.expand(download, private, self.root, {}, self.pool, report, **options)
            self.assertEqual((len(calls), report["hits"]), (4, 2))
            self.assertEqual(victim.stat().st_ino, (self.pool / "entries" / ("a" * 16) / name).stat().st_ino)
        # A dangling link where an artifact belongs is never listed, so it asks for no second pass.
        victim.unlink()
        victim.symlink_to(self.root / "gone")
        calls.clear()
        with patch.object(cache, "hydrate", hydrate):
            calls.append("one pass only")
            calls.append("no deletion")
            cache.expand(download, private, self.root, {}, self.pool, dict(hits=0, expanded=0), **options)
        self.assertEqual(len(calls), 4)

    def test_transfer_skips_linked_mappings_but_not_answered_ones_and_keeps_nested_files(self):
        download, private = self.root / "download", self.root / "private"
        folder = download / "outputs/TauCeti"
        folder.mkdir(parents=True)
        elsewhere = self.root / "elsewhere.json"
        atomic_json(elsewhere, self.RAW)
        for key in "de":
            (folder / (key * 16 + ".json")).symlink_to(elsewhere)
        (folder / ("d" * 16 + ".note")).write_text("not a mapping")
        name = "a" * 16 + ".ltar"
        for path in (download / "artifacts" / name, download / "artifacts/nested" / name):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(path.parent.name.encode())
        manifest = {key * 16: self.RAW for key in "de"}
        for deferred in (None, {}):
            target = private / str(deferred)
            cache.transfer(download, target, manifest=manifest, virtual={"e" * 16}, deferred=deferred)
            cache.write_deferred(target, deferred or {}, {k: v for k, v in (deferred or {}).items()})
            written = sorted(path.name for path in (target / "outputs/TauCeti").iterdir())
            self.assertEqual(written, ["d" * 16 + ".note", "e" * 16 + ".json"])
            self.assertEqual((target / "artifacts" / name).read_bytes(), b"artifacts")
            self.assertEqual((target / "artifacts/nested" / name).read_bytes(), b"nested")

    def test_revision_maps_are_parsed_only_when_one_has_another_toolchain(self):
        checkout, download = self.root / "checkout", self.root / "download"
        checkout.mkdir()
        git = lambda *a: subprocess.run(  # noqa: E731
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *a],
            cwd=checkout,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        git("init", "-q")
        revisions = []
        for toolchain in ("new", "own"):
            (checkout / "lean-toolchain").write_text(toolchain)
            git("add", ".")
            git("commit", "-qm", toolchain)
            revisions.append(git("rev-parse", "HEAD"))
        folder = download / "revisions/TauCeti"
        folder.mkdir(parents=True)
        (folder / (revisions[1] + ".jsonl")).write_text('"v"\n["' + "1" * 16 + '","x"]\n')
        # A revision this checkout lacks proves neither toolchain: its inputs are not foreign.
        (folder / ("0" * 40 + ".jsonl")).write_text('"v"\n["' + "3" * 16 + '","x"]\n')
        with patch.object(cache.json, "loads", side_effect=AssertionError("parsed a native map")):
            self.assertEqual(cache.foreign_inputs(download, checkout), set())
        rows = "".join(f'["{key * 16}","x"]\n' for key in "12")
        (folder / (revisions[0] + ".jsonl")).write_text('"v"\n' + rows)
        self.assertEqual(cache.foreign_inputs(download, checkout), {"2" * 16})

    def _trace(self, checkout, module, dep, outputs):
        trace = checkout / ".lake/build/lib/lean" / (module + ".trace")
        atomic_json(trace, dict(schemaVersion="2025-09-10", depHash=dep, outputs=outputs))
        for name in cache.descriptions(outputs):
            extension = name.split(".", 1)[1]
            base = checkout / ".lake/build" / ("lib/lean" if extension in ("olean", "ilean") else "ir")
            (base / (module + "." + extension + ".hash")).parent.mkdir(parents=True, exist_ok=True)
            (base / (module + "." + extension + ".hash")).write_text(name[:16])
        return trace

    def test_local_traces_that_disagree_with_ci_are_dropped(self):
        checkout = self.root / "checkout"
        ci = dict(o=["1" * 16 + ".olean"], i="2" * 16 + ".ilean", c="3" * 16 + ".c", m=True, l="4" * 16 + ".ltar")
        local = dict(o=["5" * 16 + ".olean"], i="2" * 16 + ".ilean", c="3" * 16 + ".c", m=True)
        agreeing = self._trace(checkout, "A/Same", "a" * 16, {k: v for k, v in ci.items() if k != "l"})
        restored = self._trace(checkout, "A/Restored", "b" * 16, dict(ci))
        stale = self._trace(checkout, "A/Stale", "c" * 16, local)
        own = self._trace(checkout, "A/Own", "d" * 16, local)  # CI never published this input
        ci_outputs = {"a" * 16: ci, "b" * 16: ci, "c" * 16: ci}
        report = {}
        cache.drop_disagreeing_traces(checkout, ci_outputs, report)
        self.assertTrue(agreeing.exists(), "only the archive name differs")
        self.assertTrue(restored.exists())
        self.assertTrue(own.exists())
        self.assertFalse(stale.exists())
        lib = checkout / ".lake/build/lib/lean/A"
        self.assertFalse((lib / "Stale.olean.hash").exists())
        self.assertFalse((checkout / ".lake/build/ir/A/Stale.c.hash").exists())
        self.assertTrue((lib / "Own.olean.hash").exists())
        self.assertTrue((lib / "Same.olean.hash").exists())
        self.assertEqual(
            {k: v for k, v in report.items() if k.startswith("ci_")},
            dict(ci_disagreeing_traces=1, ci_disagreeing_removed=1, ci_disagreeing_skipped=0),
        )
        report = {}
        with patch.object(Path, "unlink", side_effect=AssertionError("second pass removed something")):
            cache.drop_disagreeing_traces(checkout, ci_outputs, report)
        self.assertEqual(report["ci_disagreeing_traces"], 0)

    def test_busy_disagreeing_trace_is_deferred(self):
        from tauceti_worker.canonical_store import Guard

        checkout = self.root / "checkout"
        ci = dict(o=["1" * 16 + ".olean"], i="2" * 16 + ".ilean")
        trace = self._trace(checkout, "Busy", "c" * 16, dict(o=["5" * 16 + ".olean"], i="2" * 16 + ".ilean"))
        info = trace.lstat()
        report = {}
        cache.drop_disagreeing_traces(
            checkout, {"c" * 16: ci}, report, guard=Guard(writable={(info.st_dev, info.st_ino)})
        )
        self.assertTrue(trace.exists())
        self.assertTrue((checkout / ".lake/build/lib/lean/Busy.olean.hash").exists())
        self.assertEqual((report["ci_disagreeing_traces"], report["ci_disagreeing_skipped"]), (1, 1))

    def test_trace_changed_after_inspection_is_deferred(self):
        checkout = self.root / "checkout"
        ci = dict(o=["1" * 16 + ".olean"], i="2" * 16 + ".ilean")
        local = dict(o=["5" * 16 + ".olean"], i="2" * 16 + ".ilean")

        def modify(trace):
            with trace.open("a") as handle:
                handle.write(" ")

        def replace(trace):
            fresh = trace.with_name("fresh.json")
            fresh.write_text(trace.read_text())
            os.replace(fresh, trace)

        for change in (modify, replace):
            with self.subTest(change.__name__):
                trace = self._trace(checkout, "Moving", "c" * 16, local)
                reading = cache.read_json

                def racing(path, *args, reading=reading, trace=trace, change=change, **kwargs):
                    row = reading(path, *args, **kwargs)
                    if path == trace:
                        change(trace)  # A writer lands between inspection and unlink.
                    return row

                report = {}
                with patch.object(cache, "read_json", racing):
                    cache.drop_disagreeing_traces(checkout, {"c" * 16: ci}, report)
                self.assertTrue(trace.exists())
                self.assertTrue((checkout / ".lake/build/lib/lean/Moving.olean.hash").exists())
                self.assertEqual((report["ci_disagreeing_traces"], report["ci_disagreeing_skipped"]), (1, 1))

    def test_preparation_drops_traces_that_disagree_with_hydrated_ci_outputs(self):
        archive = "4" * 16 + ".ltar"
        entry = self.pool / "entries" / archive[:-5]
        entry.mkdir(parents=True)
        ci = dict(o=["1" * 16 + ".olean"], i="2" * 16 + ".ilean", m=True, l=archive)
        for name in cache.descriptions(ci):
            (entry / name).write_bytes(b"ci")
        atomic_json(entry / "entry.json", dict(data=ci))
        checkout = self.root / "checkout"
        stale = self._trace(checkout, "Stale", "c" * 16, dict(o=["5" * 16 + ".olean"], i="2" * 16 + ".ilean", m=True))
        private = self.root / "private"
        env = dict(LAKE_CACHE_DIR=str(private), TAUCETI_BUILD_CACHE_ROOT=str(self.pool))
        report = {}
        with cache.preparation(checkout, env, report=report) as warm:
            atomic_json(Path(warm["LAKE_CACHE_DIR"]) / "outputs/TauCeti" / ("c" * 16 + ".json"), dict(data=archive))
        self.assertFalse(stale.exists())
        self.assertEqual(report["ci_disagreeing_removed"], 1)
        self.assertEqual(json.loads((private / "outputs/TauCeti" / ("c" * 16 + ".json")).read_text())["data"], ci)

    def test_hydration_records_the_ci_outputs_it_installs(self):
        entry = self.pool / "entries" / ("a" * 16)
        entry.mkdir(parents=True)
        data = dict(o=["b" * 16 + ".olean"], i="c" * 16 + ".ilean", l="a" * 16 + ".ltar")
        for name in cache.descriptions(data):
            (entry / name).write_bytes(b"cached")
        atomic_json(entry / "entry.json", dict(data=data))
        recorded = {}
        cache.hydrate(entry, self.root / "private", ["d" * 16, "e" * 16], ci_outputs=recorded)
        self.assertEqual(recorded, {"d" * 16: data, "e" * 16: data})

    def test_download_context_never_promotes_agent_outputs(self):
        private = self.root / "private"
        (private / "outputs/TauCeti").mkdir(parents=True)
        atomic_json(
            private / "outputs/TauCeti" / ("a" * 16 + ".json"),
            dict(data=dict(o=["b" * 16 + ".olean"], i="c" * 16 + ".ilean")),
        )
        env = dict(LAKE_CACHE_DIR=str(private), TAUCETI_BUILD_CACHE_ROOT=str(self.pool))
        with cache.preparation(self.root, env) as warm:
            fresh = Path(warm["LAKE_CACHE_DIR"])
            self.assertNotEqual(fresh, private)
            self.assertFalse((fresh / "outputs").exists())
        self.assertFalse(list((self.pool / "entries").glob("*")))

    def test_corrupt_local_archive_is_refetched_once_without_manual_cleanup(self):
        private = self.root / "private"
        name = "a" * 16 + ".ltar"
        (private / "artifacts").mkdir(parents=True)
        (private / "artifacts" / name).write_bytes(b"bad")
        env = dict(LAKE_CACHE_DIR=str(private), TAUCETI_BUILD_CACHE_ROOT=str(self.pool))

        def refetch(warm):
            self.assertFalse((private / "artifacts" / name).exists())
            (Path(warm["LAKE_CACHE_DIR"]) / "artifacts" / name).write_bytes(b"good")

        with patch.object(cache, "expand", side_effect=[cache.CorruptArchive(name), None]) as expansion:
            with cache.preparation(self.root, env, refetch=refetch) as warm:
                atomic_json(Path(warm["LAKE_CACHE_DIR"]) / "outputs/TauCeti" / ("b" * 16 + ".json"), dict(data=name))
        self.assertEqual(expansion.call_count, 2)
        self.assertEqual((private / "artifacts" / name).read_bytes(), b"good")

    def test_transfer_does_not_mirror_unreferenced_seed_archives(self):
        pool_archive = self.pool / "archives" / ("a" * 16 + ".ltar")
        pool_archive.parent.mkdir(parents=True)
        pool_archive.write_bytes(b"unneeded")
        private = self.root / "private"
        env = dict(LAKE_CACHE_DIR=str(private), TAUCETI_BUILD_CACHE_ROOT=str(self.pool))
        with patch.object(cache, "expand"):
            with cache.preparation(self.root, env) as warm:
                download = Path(warm["LAKE_CACHE_DIR"])
                wanted = "b" * 16 + ".ltar"
                (download / "artifacts" / wanted).write_bytes(b"needed")
                atomic_json(download / "outputs/TauCeti" / ("c" * 16 + ".json"), dict(data=wanted))
        self.assertFalse((private / "artifacts" / pool_archive.name).exists())
        self.assertEqual((private / "artifacts" / wanted).read_bytes(), b"needed")

    def test_interrupted_fetch_preserves_good_private_mapping(self):
        private = self.root / "private"
        key = "a" * 16
        good = dict(schemaVersion=cache.SCHEMA, data="b" * 16 + ".ltar")
        target = private / "outputs/TauCeti" / (key + ".json")
        atomic_json(target, good)
        env = dict(LAKE_CACHE_DIR=str(private), TAUCETI_BUILD_CACHE_ROOT=str(self.pool))
        with self.assertRaisesRegex(OSError, "interrupted fetch"):
            with cache.preparation(self.root, env) as warm:
                partial = Path(warm["LAKE_CACHE_DIR"]) / "outputs/TauCeti" / target.name
                partial.parent.mkdir(parents=True)
                partial.write_text('{"data":')
                raise OSError("interrupted fetch")
        self.assertEqual(json.loads(target.read_text()), good)

    def test_disappearing_seed_is_an_individual_cache_miss(self):
        archives = self.pool / "archives"
        archives.mkdir(exist_ok=True)
        vanished = archives / ("a" * 16 + ".ltar")
        good = archives / ("b" * 16 + ".ltar")
        vanished.write_bytes(b"vanished")
        good.write_bytes(b"good")
        private = self.root / "private"
        env = dict(LAKE_CACHE_DIR=str(private), TAUCETI_BUILD_CACHE_ROOT=str(self.pool))
        real_link = cache.link

        def gc_race(source, target):
            if source == vanished:
                raise FileNotFoundError(source)
            real_link(source, target)

        with patch.object(cache, "link", side_effect=gc_race):
            with cache.preparation(self.root, env) as warm:
                download = Path(warm["LAKE_CACHE_DIR"])
                self.assertNotEqual(download, private)
                self.assertEqual((download / "artifacts" / good.name).read_bytes(), b"good")
                self.assertFalse((download / "artifacts" / vanished.name).exists())

    def test_seed_links_only_archives_that_history_maps_name(self):
        checkout = self.root / "checkout"
        checkout.mkdir()
        git = dict(cwd=checkout, check=True, capture_output=True)
        subprocess.run(["git", "init", "-q", "-b", "main"], **git)
        identity = ["-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(["git", *identity, "commit", "-q", "--allow-empty", "-m", "a"], **git)
        old = subprocess.run(["git", "rev-parse", "HEAD"], text=True, **git).stdout.strip()
        subprocess.run(["git", *identity, "commit", "-q", "--allow-empty", "-m", "b"], **git)
        archives = self.pool / "archives"
        archives.mkdir(exist_ok=True)
        named, private_named, unnamed = ("a" * 16 + ".ltar", "b" * 16 + ".ltar", "c" * 16 + ".ltar")
        for name in (named, unnamed):
            (archives / name).write_bytes(name.encode())
        private = self.root / "private"
        (private / "artifacts").mkdir(parents=True)
        (private / "artifacts" / private_named).write_bytes(b"private")
        (private / "artifacts" / unnamed).write_bytes(b"private unnamed")
        revisions = self.pool / "revisions/TauCeti"
        revisions.mkdir(parents=True)
        rows = [["d" * 16, named], ["e" * 16, private_named]]
        (revisions / (old + ".jsonl")).write_text("\n".join(json.dumps(row) for row in ['"2026-03-17"', *rows]))
        report = {}
        env = dict(LAKE_CACHE_DIR=str(private), TAUCETI_BUILD_CACHE_ROOT=str(self.pool))
        with patch.object(cache, "expand"), cache.preparation(checkout, env, report=report) as warm:
            seeded = sorted(p.name for p in (Path(warm["LAKE_CACHE_DIR"]) / "artifacts").iterdir())
        self.assertEqual(seeded, [named, private_named])
        self.assertEqual(report["seed_selection"], "named")
        self.assertEqual(report["seeded_artifacts"], 2)

    def test_preparation_hands_the_installed_marker_to_the_round(self):
        from tauceti_worker.agents import PR_CACHE_INSTALLED

        # The fetch runs on a copy of the round's environment; the agent's `lake` reads the marker
        # from the round's, so a successful fetch must reach it and nothing else of the copy may.
        env = dict(LAKE_CACHE_DIR=str(self.root / "private"), TAUCETI_BUILD_CACHE_ROOT=str(self.pool))
        with patch.object(cache, "expand"), cache.preparation(self.root, env) as warm:
            self.assertIsNot(warm, env)
            warm[PR_CACHE_INSTALLED] = "1"
        self.assertEqual(env[PR_CACHE_INSTALLED], "1")
        self.assertEqual(env["LAKE_CACHE_DIR"], str(self.root / "private"))

    def test_seed_falls_back_to_every_archive_without_history(self):
        archives = self.pool / "archives"
        archives.mkdir(exist_ok=True)
        (archives / ("a" * 16 + ".ltar")).write_bytes(b"a")
        revisions = self.pool / "revisions/TauCeti"
        revisions.mkdir(parents=True)
        (revisions / ("f" * 40 + ".jsonl")).write_text('"2026-03-17"\n["' + "d" * 16 + '","' + "b" * 16 + '.ltar"]')
        report = {}
        env = dict(LAKE_CACHE_DIR=str(self.root / "private"), TAUCETI_BUILD_CACHE_ROOT=str(self.pool))
        with patch.object(cache, "expand"), cache.preparation(self.root, env, report=report):
            pass
        self.assertEqual(report["seed_selection"], "all")
        self.assertEqual(report["seeded_artifacts"], 1)

    def test_preparation_lock_contention_fails_instead_of_private_fallback(self):
        from contextlib import contextmanager

        @contextmanager
        def busy(*args, **kwargs):
            raise BlockingIOError("busy")
            yield

        env = dict(LAKE_CACHE_DIR=str(self.root / "private"), TAUCETI_BUILD_CACHE_ROOT=str(self.pool))
        # An unusable lease (a lock-table error, not ordinary contention) still refuses the round.
        with patch.object(cache, "_flock", busy):
            with self.assertRaises(cache.Unavailable):
                with cache.preparation(self.root, env):
                    self.fail("must not run the round on a private cache")

    def test_download_leases_sharing_a_lock_shard_do_not_exclude_each_other(self):
        lease = cache.lock_path(self.pool, "download-prepare-a")
        with cache._flock(lease, deadline=0, shared=True), cache._flock(lease, deadline=0, shared=True):
            pass

    def test_concurrent_rounds_take_turns_and_reuse_the_first_download(self):
        checkout = self.root / "checkout"
        checkout.mkdir()
        git = dict(cwd=checkout, check=True, capture_output=True)
        subprocess.run(["git", "init", "-q", "-b", "main"], **git)
        identity = ["-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(["git", *identity, "commit", "-q", "--allow-empty", "-m", "a"], **git)
        head = subprocess.run(["git", "rev-parse", "HEAD"], text=True, **git).stdout.strip()
        archive = "a" * 16 + ".ltar"
        first_fetching, first_may_finish, first_expanding, second_seeded = (threading.Event() for _ in range(4))
        seen = {}

        def expand(download, *args, **options):
            if Path(download) == seen.get("first"):
                first_expanding.set()
                # Still expanding (and still holding its download) while the second round seeds.
                self.assertTrue(second_seeded.wait(10))

        def first():
            env = dict(LAKE_CACHE_DIR=str(self.root / "first"), TAUCETI_BUILD_CACHE_ROOT=str(self.pool))
            with cache.preparation(checkout, env) as warm:
                download = seen["first"] = Path(warm["LAKE_CACHE_DIR"])
                # Lake's fetch: the map for HEAD and the archive it names.
                (download / "artifacts").mkdir(parents=True, exist_ok=True)
                (download / "artifacts" / archive).write_bytes(b"downloaded once")
                seen["first_inode"] = (download / "artifacts" / archive).stat().st_ino
                (download / "revisions/TauCeti").mkdir(parents=True, exist_ok=True)
                rows = ['"2026-12-23"', json.dumps(["b" * 16, archive])]
                (download / "revisions/TauCeti" / (head + ".jsonl")).write_text("\n".join(rows))
                first_fetching.set()
                self.assertTrue(first_may_finish.wait(10))

        def second():
            env = dict(LAKE_CACHE_DIR=str(self.root / "second"), TAUCETI_BUILD_CACHE_ROOT=str(self.pool))
            with cache.preparation(checkout, env, report=seen.setdefault("report", {})) as warm:
                download = Path(warm["LAKE_CACHE_DIR"])
                seen["second_artifacts"] = sorted(p.name for p in (download / "artifacts").glob("*"))
                seen["second_inode"] = (download / "artifacts" / archive).stat().st_ino
                second_seeded.set()

        with patch.object(cache, "expand", side_effect=expand):
            threads = [threading.Thread(target=first)]
            threads[0].start()
            self.assertTrue(first_fetching.wait(10))
            threads.append(threading.Thread(target=second))
            threads[1].start()
            time.sleep(0.5)
            self.assertNotIn("second_artifacts", seen, "the second round fetched beside the first")
            first_may_finish.set()
            self.assertTrue(first_expanding.wait(10))
            for thread in threads:
                thread.join(20)
                self.assertFalse(thread.is_alive())
        self.assertEqual(seen["second_artifacts"], [archive])
        # The second round's seed is a link to the first round's download, not a second download.
        self.assertEqual(seen["second_inode"], seen["first_inode"])
        self.assertEqual(seen["report"]["seed_selection"], "named")
        self.assertEqual(seen["report"]["seeded_artifacts"], 1)
        self.assertGreaterEqual(seen["report"]["phases"]["fetch_turn"]["seconds"], 0.4)

    def test_fetch_turn_ends_before_expansion_and_after_a_failed_fetch(self):
        env = dict(LAKE_CACHE_DIR=str(self.root / "private"), TAUCETI_BUILD_CACHE_ROOT=str(self.pool))
        turn = cache.lock_path(self.pool, "fetch-turn")

        def free():
            with cache._flock(turn, deadline=None):
                return True

        with patch.object(cache, "expand", side_effect=lambda *a, **k: self.assertTrue(free())) as expansion:
            with cache.preparation(self.root, env):
                with self.assertRaises(BlockingIOError):
                    free()
        self.assertEqual(expansion.call_count, 1)
        with self.assertRaisesRegex(OSError, "fetch failed"):
            with cache.preparation(self.root, env):
                raise OSError("fetch failed")
        self.assertTrue(free())

    def test_other_rounds_share_only_downloads_never_private_seeds(self):
        archives = self.pool / "archives"
        archives.mkdir(exist_ok=True)
        pooled, downloaded, private_only = ("a" * 16 + ".ltar", "b" * 16 + ".ltar", "c" * 16 + ".ltar")
        (archives / pooled).write_bytes(b"pool")
        donor = self.root / "donor"
        (donor / "artifacts").mkdir(parents=True)
        (donor / "artifacts" / private_only).write_bytes(b"maybe corrupt")
        env = dict(LAKE_CACHE_DIR=str(donor), TAUCETI_BUILD_CACHE_ROOT=str(self.pool))
        leftover = self.pool / "downloads" / "prepare-abandoned"

        def abandon(download, *args, **options):
            # A round killed after its turn leaves its tree and list; a later round reads them.
            shutil.copytree(download, leftover)

        with patch.object(cache, "expand", side_effect=abandon), cache.preparation(self.root, env) as warm:
            (Path(warm["LAKE_CACHE_DIR"]) / "artifacts" / downloaded).write_bytes(b"verified by Lake")
            atomic_json(Path(warm["LAKE_CACHE_DIR"]) / "outputs/TauCeti" / ("d" * 16 + ".json"), dict(data=downloaded))
        listed = json.loads((leftover / cache.SHARED_DOWNLOADS).read_text())["archives"]
        self.assertEqual(listed, sorted([pooled, downloaded]))
        (leftover / "artifacts" / pooled).unlink()  # only the abandoned tree's own copy is left
        env = dict(LAKE_CACHE_DIR=str(self.root / "receiver"), TAUCETI_BUILD_CACHE_ROOT=str(self.pool))
        with patch.object(cache, "expand"), cache.preparation(self.root, env) as warm:
            seeded = sorted(p.name for p in (Path(warm["LAKE_CACHE_DIR"]) / "artifacts").iterdir())
        self.assertEqual(seeded, [pooled, downloaded])

    def test_a_fetch_turn_held_too_long_is_passed_by(self):
        env = dict(LAKE_CACHE_DIR=str(self.root / "private"), TAUCETI_BUILD_CACHE_ROOT=str(self.pool))
        report = {}
        with patch.object(cache, "FETCH_TURN_SECONDS", 0.5), patch.object(cache, "expand"):
            with cache._flock(cache.lock_path(self.pool, "fetch-turn"), deadline=None):
                with cache.preparation(self.root, env, report=report):
                    pass
        self.assertGreaterEqual(report["phases"]["fetch_turn"]["seconds"], 0.4)

    def test_entry_lock_contention_waits_then_fails_at_the_deadline(self):
        import fcntl
        import time

        download = self.root / "download"
        atomic_json(download / "outputs/TauCeti" / ("b" * 16 + ".json"), dict(data="a" * 16 + ".ltar"))
        with cache.locked(self.pool, "a" * 16):
            started = time.monotonic()
            with self.assertRaisesRegex(cache.Unavailable, "still locked"):
                cache.expand(
                    download,
                    self.root / "private",
                    self.root,
                    {},
                    self.pool,
                    dict(hits=0, expanded=0),
                    deadline=time.monotonic() + 0.5,
                )
            self.assertGreaterEqual(time.monotonic() - started, 0.4)
        # Released by a concurrent publisher before the deadline: wait, then hydrate its entry.
        entry = self.pool / "entries" / ("a" * 16)
        data = dict(o=["c" * 16 + ".olean"], i="d" * 16 + ".ilean")
        for name in cache.descriptions(data):
            (entry / name).parent.mkdir(parents=True, exist_ok=True)
            (entry / name).write_bytes(b"x")
        atomic_json(entry / "entry.json", dict(data=data))
        path = next((self.pool / "locks").glob("entry-*.lock"))
        holder = path.open("a+")
        fcntl.flock(holder, fcntl.LOCK_EX)
        import threading

        threading.Timer(0.3, holder.close).start()
        report = dict(hits=0, expanded=0)
        cache.expand(download, self.root / "private", self.root, {}, self.pool, report, deadline=time.monotonic() + 10)
        self.assertEqual(report["hits"], 1)

    def warm_entries(self, keys, download):
        for index, key in enumerate(keys):
            entry = self.pool / "entries" / key
            data = dict(o=[f"{index:016x}.olean"], i=f"{index:016x}.ilean")
            entry.mkdir(parents=True)
            for name in cache.descriptions(data):
                (entry / name).write_bytes(key.encode())
            atomic_json(entry / "entry.json", dict(data=data))
            atomic_json(download / "outputs/TauCeti" / (f"{index + 1:016x}" + ".json"), dict(data=key + ".ltar"))

    def test_entry_lock_shard_collisions_within_a_batch_do_not_self_deadlock(self):
        import time

        keys = ["0000000000000036", "000000000000005b"]
        self.assertEqual(cache.lock_path(self.pool, keys[0]), cache.lock_path(self.pool, keys[1]))
        download = self.root / "download"
        self.warm_entries(keys, download)
        report = dict(hits=0, expanded=0)
        started = time.monotonic()
        # A self-deadlock would wait out the whole deadline; the bound sits well inside it.
        cache.expand(download, self.root / "private", self.root, {}, self.pool, report, deadline=started + 60)
        self.assertEqual(report["hits"], 2)
        self.assertLess(time.monotonic() - started, 30)

    def test_reversed_batches_on_two_workers_do_not_deadlock(self):
        import threading
        import time

        keys = [f"{n:016x}" for n in range(0, 4000, 7)][:128]
        forward, backward = self.root / "forward", self.root / "backward"
        self.warm_entries(keys, forward)
        for index, key in enumerate(reversed(keys)):
            atomic_json(backward / "outputs/TauCeti" / (f"{index + 1:016x}" + ".json"), dict(data=key + ".ltar"))
        reports, errors = {}, []

        def run(download):
            try:
                report = reports[download.name] = dict(hits=0, expanded=0)
                for _ in range(5):
                    cache.expand(
                        download,
                        self.root / ("private-" + download.name),
                        self.root,
                        {},
                        self.pool,
                        report,
                        deadline=time.monotonic() + 10,
                    )
            except Exception as error:  # noqa: BLE001 - asserted below
                errors.append(error)

        threads = [threading.Thread(target=run, args=(d,)) for d in (forward, backward)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual({r["hits"] for r in reports.values()}, {5 * len(keys)})

    def test_hydrating_a_published_entry_never_waits_for_another_hydration(self):
        import fcntl
        import time

        keys = [f"{n:016x}" for n in range(0, 2000, 13)][:64]
        download = self.root / "download"
        self.warm_entries(keys, download)
        # Another round is hydrating the same entries: it holds their shard locks SHARED.
        paths = sorted({cache.lock_path(self.pool, key) for key in keys})
        paths[0].parent.mkdir(parents=True, exist_ok=True)
        held = [path.open("a+") for path in paths]
        for stream in held:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        try:
            report = dict(hits=0, expanded=0)
            started = time.monotonic()
            cache.expand(download, self.root / "reader", self.root, {}, self.pool, report, deadline=started + 60)
            self.assertEqual(report["hits"], len(keys))
            self.assertLess(time.monotonic() - started, 30)
            # A publisher or collector still needs the exclusive lock, which readers exclude.
            with self.assertRaises(BlockingIOError):
                with cache.locked_all(self.pool, keys[:1], deadline=time.monotonic()):
                    pass
        finally:
            for stream in held:
                stream.close()

    def test_refetch_failure_after_corrupt_archive_fails_preparation(self):
        from tauceti_worker.config import NoProgress

        env = dict(LAKE_CACHE_DIR=str(self.root / "private"), TAUCETI_BUILD_CACHE_ROOT=str(self.pool))
        with patch.object(cache, "expand", side_effect=cache.CorruptArchive("a" * 16 + ".ltar")):
            with self.assertRaisesRegex(cache.Unavailable, "offline"):
                with cache.preparation(self.root, env, refetch=lambda _: (_ for _ in ()).throw(NoProgress("offline"))):
                    pass

    def test_hydration_space_error_preserves_good_pool_entry(self):
        entry = self.pool / "entries" / ("a" * 16)
        entry.mkdir(parents=True)
        atomic_json(entry / "entry.json", dict(data={}))
        download = self.root / "download"
        atomic_json(download / "outputs/TauCeti" / ("b" * 16 + ".json"), dict(data="a" * 16 + ".ltar"))
        with (
            patch.object(cache, "hydrate", side_effect=OSError("no space")),
            patch.object(cache, "native", side_effect=AssertionError("must not expand good entry")),
        ):
            with self.assertRaisesRegex(OSError, "no space"):
                cache.expand(download, self.root / "private", self.root, {}, self.pool, dict(hits=0, expanded=0))
        self.assertTrue((entry / "entry.json").is_file())

    def test_link_failure_raises_instead_of_copying(self):
        import errno

        source = self.root / "source"
        source.write_bytes(b"bytes")
        for code in (errno.EXDEV, errno.EPERM):
            target = self.root / f"target-{code}"
            with patch.object(cache.os, "link", side_effect=OSError(code, os.strerror(code))):
                with self.assertRaises(cache.SharedLinkUnavailable):
                    cache.link(source, target)
            self.assertFalse(target.exists())
        cache.link(source, self.root / "linked")
        cache.link(source, self.root / "linked")  # An existing link is success.
        self.assertEqual((self.root / "linked").stat().st_ino, source.stat().st_ino)
        with self.assertRaises(FileNotFoundError):
            cache.link(self.root / "vanished", self.root / "never")

    def test_native_helper_failure_fails_partial_expansion(self):
        download = self.root / "download"
        for key, archive in (("b", "a"), ("c", "e")):
            atomic_json(download / "outputs/TauCeti" / (key * 16 + ".json"), dict(data=archive * 16 + ".ltar"))
        entry = self.pool / "entries" / ("a" * 16)
        data = dict(o=["c" * 16 + ".olean"], i="d" * 16 + ".ilean")
        for name in cache.descriptions(data):
            (entry / name).parent.mkdir(parents=True, exist_ok=True)
            (entry / name).write_bytes(b"x")
        atomic_json(entry / "entry.json", dict(data=data))
        # One archive hydrates from the pool; the other needs the toolchain's hash helper.
        with (
            patch.object(cache, "native", side_effect=OSError("helper unavailable")),
            self.assertRaisesRegex(OSError, "helper unavailable"),
        ):
            cache.expand(download, self.root / "private", self.root, {}, self.pool, dict(hits=0, expanded=0))
        env = dict(LAKE_CACHE_DIR=str(self.root / "private"), TAUCETI_BUILD_CACHE_ROOT=str(self.pool))
        with patch.object(cache, "native", side_effect=OSError("helper unavailable")):
            with self.assertRaisesRegex(cache.Unavailable, "helper unavailable"):
                with cache.preparation(self.root, env) as warm:
                    shutil.copytree(download / "outputs", Path(warm["LAKE_CACHE_DIR"]) / "outputs")

    def test_helper_deadline_is_retried_with_a_longer_one_only_during_expansion(self):
        deadlines = []

        def run(command, *, timeout, **options):
            deadlines.append(timeout)
            if len(deadlines) < 3:
                raise subprocess.TimeoutExpired(command, timeout)
            return "ok"

        # Outside expansion (the canonical store's relinking budgets its own time) nothing is retried.
        with self.assertRaises(subprocess.TimeoutExpired):
            cache.run_tool(run, ["helper"], timeout=10)
        self.assertEqual(deadlines, [10])
        deadlines.clear()
        cleared = []
        token = cache.RETRY_TOOLS.set(True)
        self.addCleanup(cache.RETRY_TOOLS.reset, token)
        self.assertEqual(cache.run_tool(run, ["helper"], timeout=10, reset=lambda: cleared.append(1)), "ok")
        self.assertEqual(deadlines, [10, 20, 40])
        self.assertEqual(len(cleared), 2)

    def test_helper_that_keeps_expiring_still_fails_the_preparation(self):
        deadlines = []

        def run(command, *, timeout, **options):
            deadlines.append(timeout)
            raise subprocess.TimeoutExpired(command, timeout)

        token = cache.RETRY_TOOLS.set(True)
        self.addCleanup(cache.RETRY_TOOLS.reset, token)
        with self.assertRaises(subprocess.TimeoutExpired):
            cache.run_tool(run, ["helper"], timeout=5)
        self.assertEqual(deadlines, [5, 10, 20])

    def test_helper_build_retries_lean_and_marks_only_a_broken_toolchain(self):
        # A busy host's slow `lean -c` is retried; a timeout never disables the toolchain for an
        # hour; `leanc` is not retried (its compiler outlives a timeout); a real failure is marked.
        prefix = self.root / "toolchain"
        (prefix / "bin").mkdir(parents=True)
        (prefix / "bin/lean").write_bytes(b"lean")
        token = cache.RETRY_TOOLS.set(True)
        self.addCleanup(cache.RETRY_TOOLS.reset, token)

        def build(outcomes):
            calls = []

            def run(command, *, cwd, timeout, **options):
                tool = Path(command[0]).name
                calls.append((tool, timeout))
                outcome = outcomes.pop(0)
                if outcome == "slow":
                    raise subprocess.TimeoutExpired(command, timeout)
                if outcome == "broken":
                    raise subprocess.CalledProcessError(1, command)
                (Path(cwd) / ("Main.c" if tool == "lean" else "hash")).write_bytes(tool.encode())

            with patch.object(cache, "lean_prefix", return_value=prefix), patch.object(subprocess, "run", run):
                try:
                    return calls, cache.native(self.root, {}, self.pool)
                except subprocess.SubprocessError as error:
                    return calls, error

        markers = lambda: list((self.pool / "helpers").glob("*.failed.json"))  # noqa: E731
        calls, result = build(["slow", "ok", "slow"])
        self.assertEqual(calls, [("lean", 30), ("lean", 60), ("leanc", 30)])
        self.assertIsInstance(result, subprocess.TimeoutExpired)
        self.assertEqual(markers(), [])
        calls, result = build(["slow", "ok", "ok"])
        self.assertEqual(calls, [("lean", 30), ("lean", 60), ("leanc", 30)])
        self.assertEqual(result.read_bytes(), b"leanc")
        result.unlink()
        calls, result = build(["broken"])
        self.assertIsInstance(result, subprocess.CalledProcessError)
        self.assertEqual(len(markers()), 1)

    def test_helper_compiles_with_the_real_lean_when_the_pressure_wrapper_refuses(self):
        # ref-474: a worker's prefix is its lean-pressure overlay, whose `bin/lean` waits while host
        # memory use is over its limit. On a host full of CI VMs it never started the 1 s helper
        # compile, and every round's helper build timed out. The real toolchain `lean` is used.
        import importlib.machinery
        import importlib.util

        script = Path(cache.HERE) / "scripts/tauceti-lean"
        loader = importlib.machinery.SourceFileLoader("lean_pressure_for_helper", str(script))
        gate = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(gate)
        toolchain = self.root / "toolchain"
        (toolchain / "bin").mkdir(parents=True)
        (toolchain / "lib/lean").mkdir(parents=True)
        (toolchain / "bin/lean").write_text('#!/bin/sh\necho "int main;" > Main.c\n')
        (toolchain / "bin/leanc").write_text("#!/bin/sh\ncp Main.c hash\n")
        for tool in ("lean", "leanc"):
            (toolchain / "bin" / tool).chmod(0o755)
        with patch.dict(os.environ, XDG_CACHE_HOME=str(self.root / "xdg")):
            overlay = gate.overlay(toolchain / "bin/lean")  # the real wrapper's own layout
        self.assertEqual(cache.unwrapped_lean(overlay / "bin/lean"), (toolchain / "bin/lean").resolve())
        # The wrapper refusing to start Lean (memory over its limit) leaves a trace if it runs at all.
        refused = self.root / "wrapper-ran"
        future = "from __future__ import annotations\n"
        refuse = f"import sys; open({str(refused)!r}, 'w').close(); sys.exit(2)\n"
        wrapper = (overlay / "bin/lean").read_text().replace(future, future + refuse, 1)
        (overlay / "bin/lean").write_text(wrapper)
        self.assertEqual(cache.unwrapped_lean(overlay / "bin/lean"), (toolchain / "bin/lean").resolve())
        with patch.object(cache, "lean_prefix", return_value=overlay):
            helper = cache.native(self.root, dict(os.environ), self.pool)
        self.assertEqual(helper.read_text(), "int main;\n")
        self.assertFalse(refused.exists(), "the helper compile went through the lean-pressure wrapper")
        self.assertEqual(list((self.pool / "helpers").glob("*.failed.json")), [])
        # Another round building the same helper: the canonical store fails at once, expansion waits.
        helper.unlink()
        held, release = threading.Event(), threading.Event()

        def other_round():
            with cache.locked(self.pool, "helper-" + helper.name):
                held.set()
                release.wait(10)
                helper.write_text("theirs")

        builder = threading.Thread(target=other_round)
        builder.start()
        self.addCleanup(builder.join)
        self.addCleanup(release.set)
        held.wait(10)
        with patch.object(cache, "lean_prefix", return_value=overlay):
            with self.assertRaises(BlockingIOError):
                cache.native(self.root, dict(os.environ), self.pool)
            threading.Timer(0.3, release.set).start()
            waited = cache.native(self.root, dict(os.environ), self.pool, deadline=time.monotonic() + 10)
        self.assertEqual(waited.read_text(), "theirs")
        # A bare toolchain (no wrapper) is its own compiler; a wrapper naming no compiler is an error.
        self.assertEqual(cache.unwrapped_lean(toolchain / "bin/lean"), (toolchain / "bin/lean").resolve())
        (overlay / cache.PRESSURE_MARKER).unlink()
        with self.assertRaisesRegex(OSError, "names no compiler"):
            cache.unwrapped_lean(overlay / "bin/lean")

    def test_helper_is_built_before_taking_exclusive_entry_locks(self):
        # ref-474: the helper was built while this round held the exclusive locks of the entries it
        # must publish, which every other round needing them waits on with no deadline. A helper
        # build that took 3.5 minutes to time out then held up every round on the host in turn.
        download = self.root / "download"
        archives = ["a" * 16 + ".ltar", "e" * 16 + ".ltar"]
        for key, archive in zip(("b", "c"), archives, strict=True):
            atomic_json(download / "outputs/TauCeti" / (key * 16 + ".json"), dict(data=archive))
        probes = []

        def slow_helper(cwd, env, pool, *, deadline=None):
            # Another round wanting the same entries must get their locks while this build runs.
            with cache.locked_all(pool, [a[:-5] for a in archives], deadline=None):
                probes.append("free")
            raise subprocess.TimeoutExpired(["lean", "-c", "Main.c", "Main.lean"], 120)

        with (
            patch.object(cache, "native", slow_helper),
            self.assertRaises(subprocess.TimeoutExpired),
        ):
            cache.expand(download, self.root / "private", self.root, {}, self.pool, dict(hits=0, expanded=0))
        self.assertEqual(probes, ["free"])
        self.assertFalse((self.pool / "entries").exists() and any((self.pool / "entries").iterdir()))
        # A round with nothing to publish never builds the helper.
        for archive in archives:
            entry = self.pool / "entries" / archive[:-5]
            data = dict(o=["c" * 16 + ".olean"], i="d" * 16 + ".ilean")
            for name in cache.descriptions(data):
                (entry / name).parent.mkdir(parents=True, exist_ok=True)
                (entry / name).write_bytes(b"x")
            atomic_json(entry / "entry.json", dict(data=data))
        with patch.object(cache, "native", side_effect=AssertionError("built a helper with nothing to publish")):
            cache.expand(download, self.root / "private", self.root, {}, self.pool, dict(hits=0, expanded=0))

    def test_non_timeout_helper_failure_is_not_retried(self):
        calls = []

        def run(command, *, timeout, **options):
            calls.append(timeout)
            raise subprocess.CalledProcessError(1, command)

        token = cache.RETRY_TOOLS.set(True)
        self.addCleanup(cache.RETRY_TOOLS.reset, token)
        with self.assertRaises(subprocess.CalledProcessError):
            cache.run_tool(run, ["helper"], timeout=5)
        self.assertEqual(calls, [5])

    def test_expired_leantar_is_retried_into_empty_output_directories(self):
        download = self.root / "download"
        archive = "a" * 16 + ".ltar"
        atomic_json(download / "outputs/TauCeti" / ("b" * 16 + ".json"), dict(data=archive))
        (download / "artifacts").mkdir(parents=True)
        (download / "artifacts" / archive).write_bytes(b"x")
        prefix = self.root / "toolchain"
        seen = []

        def leantar(command, *, timeout, input, **options):
            bases = [Path(base) for job in json.loads(input) for base in job["base"]]
            seen.append((timeout, [sorted(p.name for p in base.iterdir()) for base in bases]))
            if len(seen) == 1:
                for base in bases:
                    (base / "partial.olean").write_bytes(b"half")
                raise subprocess.TimeoutExpired(command, timeout)

        class Stop(Exception):
            pass

        def hashes(program, paths, directory):
            if not seen:
                return {str(download / "artifacts" / archive): archive[:-5]}
            raise Stop

        with (
            patch.object(cache, "native", return_value="/bin/helper"),
            patch.object(cache, "lean_prefix", return_value=prefix),
            patch.object(cache, "hashes", hashes),
            patch.object(subprocess, "run", leantar),
            self.assertRaises(Stop),
        ):
            cache.expand(download, self.root / "private", self.root, {}, self.pool, dict(hits=0, expanded=0))
        self.assertEqual(seen, [(60, [[], []]), (120, [[], []])])
        self.assertFalse(cache.RETRY_TOOLS.get())

    def test_hash_helper_survives_one_expired_deadline_during_expansion(self):
        calls = []

        def check_output(command, **options):
            calls.append(options["timeout"])
            if len(calls) == 1:
                raise subprocess.TimeoutExpired(command, options["timeout"])
            return json.dumps(["/x", 255]) + "\n"

        token = cache.RETRY_TOOLS.set(True)
        self.addCleanup(cache.RETRY_TOOLS.reset, token)
        with patch.object(subprocess, "check_output", check_output):
            self.assertEqual(cache.hashes("/bin/helper", [Path("/x")], self.root), {"/x": "00000000000000ff"})
        self.assertEqual(calls, [45, 90])

    def test_outputs_only_another_toolchains_revisions_list_are_not_expanded(self):
        # The main warm-up fetches main's outputs under main's toolchain; a checkout still on the
        # old one must not unpack them with its own leantar, which may not read their format.
        repo = self.root / "repo"
        repo.mkdir()

        def git(*args):
            return subprocess.run(
                ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                cwd=repo,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

        git("init", "-q")
        (repo / "lean-toolchain").write_text("leanprover/lean4:v4.37.0-rc1\n")
        git("add", ".")
        git("commit", "-qm", "main")
        main = git("rev-parse", "HEAD")
        (repo / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n")
        git("commit", "-qam", "checkout")
        head = git("rev-parse", "HEAD")
        download = self.root / "download"
        revisions = download / "revisions/TauCeti"
        revisions.mkdir(parents=True)
        # "b" is the checkout's; "c" only main's; "f" both list. A revision the checkout lacks
        # proves nothing: its "9" stays expandable, and its "c" does not make main's expandable.
        listed = {head: ["b", "f"], main: ["c", "f"], "0" * 40: ["9", "c"]}
        for revision, keys in listed.items():
            lines = ['"2026-03-17"', *(json.dumps([key * 16, key * 16 + ".ltar"]) for key in keys)]
            (revisions / (revision + ".jsonl")).write_text("\n".join(lines) + "\n")
        self.assertEqual(cache.foreign_inputs(download, repo), {"c" * 16})
        atomic_json(download / "outputs/TauCeti" / ("b" * 16 + ".json"), dict(data="a" * 16 + ".ltar"))
        atomic_json(download / "outputs/TauCeti" / ("c" * 16 + ".json"), dict(data="e" * 16 + ".ltar"))
        entry = self.pool / "entries" / ("a" * 16)
        data = dict(o=["d" * 16 + ".olean"], i="9" * 16 + ".ilean")
        for name in cache.descriptions(data):
            (entry / name).parent.mkdir(parents=True, exist_ok=True)
            (entry / name).write_bytes(b"x")
        atomic_json(entry / "entry.json", dict(data=data))
        report = dict(hits=0, expanded=0)
        with patch.object(cache, "native", side_effect=AssertionError("must not expand main's archive")):
            cache.expand(download, self.root / "private", repo, {}, self.pool, report)
        self.assertEqual((report["hits"], report["foreign_toolchain"]), (1, 1))
        # Without a lean-toolchain every mapping is expanded, as before.
        self.assertEqual(cache.foreign_inputs(download, self.root), set())

    def test_preparation_requires_one_filesystem(self):
        env = dict(LAKE_CACHE_DIR=str(self.root / "private"), TAUCETI_BUILD_CACHE_ROOT=str(self.pool))
        real_stat = Path.stat

        def elsewhere(path, *args, **kwargs):
            info = real_stat(path, *args, **kwargs)
            if path == self.root / "private" or path == self.root:
                return os.stat_result((info.st_mode, info.st_ino, info.st_dev + 1, *tuple(info)[3:]))
            return info

        (self.root / "private").mkdir()
        with patch.object(Path, "stat", elsewhere):
            with self.assertRaisesRegex(cache.SharedLinkUnavailable, "different filesystems"):
                with cache.preparation(self.root, env):
                    self.fail("must not prepare across filesystems")

    @unittest.skipUnless(shutil.which("lean") and shutil.which("lake"), "Lean/Lake needed for native fixture")
    def test_real_lake_restores_without_unpack_and_rebuild_preserves_other_worker(self):
        prefix = Path(subprocess.check_output(["lean", "--print-prefix"], text=True).strip())
        if not (prefix / "bin/leantar").is_file():
            self.skipTest("toolchain has no leantar")
        project = self.root / "project"
        project.mkdir()
        (project / "lakefile.toml").write_text('name = "cache_fixture"\n[[lean_lib]]\nname = "CacheFixture"\n')
        source = project / "CacheFixture.lean"
        source.write_text("module\npublic def answer : Nat := 42\n")
        env = dict(
            os.environ,
            PATH=str(prefix / "bin") + ":" + os.environ["PATH"],
            LAKE_ARTIFACT_CACHE="0",
            LAKE_RESTORE_ARTIFACTS="1",
        )

        def lake(*args, **extra):
            return subprocess.run(
                [str(prefix / "bin/lake"), *args],
                cwd=project,
                env={**env, **extra},
                check=True,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            ).stdout

        lake("build", "+CacheFixture:ltar")
        archive = next((project / ".lake/build").rglob("*.ltar"))
        trace = json.loads(next((project / ".lake/build").rglob("*.trace")).read_text())
        input_hash = trace["depHash"]
        program = cache.native(project, env, self.pool)
        archive_hash = cache.hashes(program, [archive], self.root)[str(archive)]
        download = self.root / "download"
        (download / "artifacts").mkdir(parents=True)
        shutil.copyfile(archive, download / "artifacts" / (archive_hash + ".ltar"))
        atomic_json(download / "outputs/TauCeti" / (input_hash + ".json"), dict(data=archive_hash + ".ltar"))
        atomic_json(download / "outputs/TauCeti" / ("e" * 16 + ".json"), dict(data=archive_hash + ".ltar"))
        first = self.root / "first"
        second = self.root / "second"
        report = dict(hits=0, expanded=0)
        cache.expand(download, first, project, env, self.pool, report)
        self.assertEqual((report["hits"], report["expanded"]), (0, 1))
        self.assertTrue((first / "outputs/TauCeti" / ("e" * 16 + ".json")).exists())
        with (
            patch.object(cache, "native", side_effect=AssertionError("warm hit needs no helper")),
            patch.object(cache.subprocess, "run", side_effect=AssertionError("warm hit must not unpack")),
        ):
            report = dict(hits=0, expanded=0)
            cache.expand(download, second, project, env, self.pool, report)
        self.assertEqual((report["hits"], report["expanded"]), (1, 0))
        # Use the actual project scope to ask Lake to restore this mapping.
        mapping = second / "outputs/TauCeti" / (input_hash + ".json")
        scoped = second / "outputs/cache_fixture" / mapping.name
        scoped.parent.mkdir(parents=True)
        shutil.copyfile(mapping, scoped)
        shutil.rmtree(project / ".lake/build")
        result = lake("build", "CacheFixture", LAKE_CACHE_DIR=str(second), LAKE_ARTIFACT_CACHE="1")
        self.assertNotIn("Unpacked", result)
        self.assertNotIn("Built CacheFixture", result)
        outputs = json.loads(mapping.read_text())["data"]
        shared = first / "artifacts" / outputs["o"][0]
        before = shared.read_bytes()
        source.write_text("module\npublic def changedAnswer : Nat := 43\n")
        lake("build", "CacheFixture", LAKE_CACHE_DIR=str(second), LAKE_ARTIFACT_CACHE="1")
        self.assertEqual(shared.read_bytes(), before)
        self.assertNotEqual((project / ".lake/build/lib/lean/CacheFixture.olean").read_bytes(), before)
        # A modified/truncated compressed artifact is never admitted to the pool.
        bad = self.root / "bad"
        shutil.copytree(download, bad)
        (bad / "artifacts" / (archive_hash + ".ltar")).unlink()
        (bad / "artifacts" / (archive_hash + ".ltar")).write_bytes(b"corrupt")
        shutil.rmtree(self.pool / "entries" / archive_hash)
        with self.assertRaisesRegex(ValueError, "hash mismatch"):
            cache.expand(bad, self.root / "third", project, env, self.pool, dict(hits=0, expanded=0))

    @unittest.skipUnless(shutil.which("lean") and shutil.which("lake"), "Lean/Lake needed for native fixture")
    def test_real_lake_restores_ci_outputs_after_a_disagreeing_trace_is_dropped(self):
        prefix = Path(subprocess.check_output(["lean", "--print-prefix"], text=True).strip())
        if not (prefix / "bin/leantar").is_file():
            self.skipTest("toolchain has no leantar")
        project = self.root / "project"
        project.mkdir()
        (project / "lakefile.toml").write_text(
            'name = "cache_fixture"\n[[lean_lib]]\nname = "CacheFixture"\nroots = ["CacheFixture", "CacheFixtureUse"]\n'
        )
        (project / "CacheFixture.lean").write_text("module\npublic def answer : Nat := 42\n")
        (project / "CacheFixtureUse.lean").write_text(
            "module\npublic import CacheFixture\npublic def twice : Nat := answer + answer\n"
        )
        env = dict(
            os.environ,
            PATH=str(prefix / "bin") + ":" + os.environ["PATH"],
            LAKE_ARTIFACT_CACHE="0",
            LAKE_RESTORE_ARTIFACTS="1",
        )

        def lake(*args, **extra):
            return subprocess.run(
                [str(prefix / "bin/lake"), *args],
                cwd=project,
                env={**env, **extra},
                check=True,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            ).stdout

        # CI's build of both modules, published as archives keyed by their input hashes.
        lake("build", "+CacheFixture:ltar", "+CacheFixtureUse:ltar")
        lib = project / ".lake/build/lib/lean"
        program = cache.native(project, env, self.pool)
        download = self.root / "download"
        (download / "artifacts").mkdir(parents=True)
        hashes, ci_bytes = {}, {}
        for module in ("CacheFixture", "CacheFixtureUse"):
            archive = project / ".lake/build/ir" / (module + ".ltar")
            archive_hash = cache.hashes(program, [archive], self.root)[str(archive)]
            shutil.copyfile(archive, download / "artifacts" / (archive_hash + ".ltar"))
            hashes[module] = json.loads((lib / (module + ".trace")).read_text())["depHash"]
            atomic_json(download / "outputs/TauCeti" / (hashes[module] + ".json"), dict(data=archive_hash + ".ltar"))
            ci_bytes[module] = {ext: (lib / (module + ext)).read_bytes() for ext in (".olean", ".olean.private")}
        private = self.root / "private"
        ci_outputs = {}
        cache.expand(download, private, project, env, self.pool, dict(hits=0, expanded=0), ci_outputs=ci_outputs)
        for key in hashes.values():
            mapping = private / "outputs/TauCeti" / (key + ".json")
            scoped = private / "outputs/cache_fixture" / mapping.name
            scoped.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(mapping, scoped)
        # A local build of the same upstream input whose public .olean matches CI's but whose
        # .olean.private does not, as serial elaboration made. Everything built above it records an
        # input hash CI never published.
        upstream = json.loads((lib / "CacheFixture.trace").read_text())
        upstream["outputs"].pop("l", None)
        olean_private = lib / "CacheFixture.olean.private"
        names = upstream["outputs"]["o"]
        names[[n.endswith(".olean.private") for n in names].index(True)] = "f" * 16 + ".olean.private"
        (lib / "CacheFixture.trace").write_text(json.dumps(upstream))
        olean_private.unlink()
        olean_private.write_bytes(ci_bytes["CacheFixture"][".olean.private"] + b"local")
        downstream = json.loads((lib / "CacheFixtureUse.trace").read_text())
        downstream["depHash"] = "e" * 16
        downstream["outputs"].pop("l", None)
        (lib / "CacheFixtureUse.trace").write_text(json.dumps(downstream))
        report = {}
        cache.drop_disagreeing_traces(project, ci_outputs, report)
        self.assertEqual(report["ci_disagreeing_removed"], 1)  # the downstream trace is not CI's
        result = lake("build", "CacheFixtureUse", LAKE_CACHE_DIR=str(private), LAKE_ARTIFACT_CACHE="1")
        self.assertNotIn("Built CacheFixture", result)
        for module, expected in ci_bytes.items():
            for ext, data in expected.items():
                self.assertEqual((lib / (module + ext)).read_bytes(), data, module + ext)
        restored = json.loads((lib / "CacheFixture.trace").read_text())["outputs"]["o"]
        name = next(n for n in restored if n.endswith(".olean.private"))
        self.assertTrue(os.path.samefile(olean_private, private / "artifacts" / name), "restored by hard link")


if __name__ == "__main__":
    unittest.main()
