#!/usr/bin/env python3
"""A verification build's archives are uploaded while it runs (``repair_stream_publish``).

The properties that matter:

* only archives the build wrote (newer than its start), settled and regular, are read;
* the bytes uploaded are a private copy whose Lake hash is the archive's name; a copy that does not
  hash to its name is not uploaded, is tried again, and is given up after ``TRIES`` passes;
* uploads go to the URLs the final publication uses, through the host's upload record, so that
  publication then uploads only the map;
* a failed PUT is tried again on a later pass;
* the background thread starts and stops without waiting on the build, and errors never escape;
* ``start_for`` starts nothing without publication settings or with the switch off.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from queue_repair_upload import BASE, CURL, REPO, REV, TOOLCHAIN  # noqa: E402

from tauceti_queue import repair, repair_publish, repair_stream_publish, repair_upload  # noqa: E402


def fake_hasher(paths):
    """Each archive's "Lake hash" is its first 16 bytes, so a well-formed fixture names its own hash."""
    return {str(p): Path(p).read_bytes()[:16].decode(errors="replace") for p in paths}


class Stream(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.bucket = self.root / "bucket"
        self.bucket.mkdir()
        curl = self.root / "curl"
        curl.write_text(CURL)
        curl.chmod(curl.stat().st_mode | stat.S_IXUSR)
        self.env = dict(os.environ, CURL=str(curl), BUCKET=str(self.bucket))
        self.pool = self.root / "pool"
        (self.pool / "artifacts").mkdir(parents=True)
        self.record = self.root / "cache" / "repair-uploaded.sqlite3"
        self.started = time.time()

    def archive(self, name: str, content: bytes | None = None, age: float = 0.0) -> Path:
        path = self.pool / "artifacts" / f"{name}.ltar"
        path.write_bytes(name.encode() + b"-archive" if content is None else content)
        when = time.time() - age
        os.utime(path, (when, when))
        return path

    def stream(self, **overrides) -> repair_stream_publish.ArchiveStream:
        values = dict(
            pool=self.pool,
            base=BASE,
            repository=REPO,
            key="id:secret",
            hasher=fake_hasher,
            log_path=self.root / "logs" / "stream-publish.log",
            record_path=self.record,
            env=self.env,
            settle=0.0,
            since=self.started,
        )
        values.update(overrides)
        return repair_stream_publish.ArchiveStream(**values)

    def requests(self) -> list[str]:
        path = self.bucket / "requests.log"
        lines = path.read_text().splitlines() if path.exists() else []
        path.unlink(missing_ok=True)
        return lines

    def art(self, h: str) -> str:
        return f"{BASE}/artifacts/{REPO}/{h}.art"

    def sweep(self, stream, **env) -> None:
        record = repair_upload.UploadRecord(self.record)
        try:
            with mock.patch.dict(stream.env, env):
                stream.sweep(record)
        finally:
            record.close()

    def test_uploads_the_archives_the_build_wrote_and_publication_then_puts_only_the_map(self):
        self.archive("0000000000000000", age=3600)  # restored before the build: not this build's
        new = ["00aa00aa00aa00aa", "11bb11bb11bb11bb"]
        for h in new:
            self.archive(h)
        stream = self.stream()
        self.sweep(stream)
        requests = self.requests()
        self.assertEqual(
            sorted(r for r in requests if r.startswith("PUT")),
            [f"PUT {self.art(h)} {repair_upload.ARTIFACT_TYPE}" for h in new],
        )
        self.assertNotIn(self.art("0000000000000000"), " ".join(requests))
        for h in new:
            key = self.bucket / f"artifacts/{REPO}/{h}.art"
            self.assertEqual(key.read_bytes(), (self.pool / "artifacts" / f"{h}.ltar").read_bytes())
        self.assertEqual(stream.summary()["uploaded"], 2)
        # A second pass reads nothing again.
        self.sweep(stream)
        self.assertEqual(self.requests(), [])
        # The final publication finds both in the host record: only the map is sent.
        stage = self.root / "stage"
        stage.mkdir()
        rows = ['"2026-03-17"']
        for i, h in enumerate(new):
            (stage / f"{h}.ltar").write_bytes((self.pool / "artifacts" / f"{h}.ltar").read_bytes())
            rows.append(json.dumps([f"{i:016x}", f"{h}.ltar"]))
        (stage / "outputs.jsonl").write_text("\n".join(rows) + "\n")
        result = repair_upload.upload(
            stage,
            base=BASE,
            repository=REPO,
            toolchain=TOOLCHAIN,
            revision=REV,
            key="id:secret",
            env=self.env,
            log_path=self.root / "logs" / "cache-put.log",
            timeout=60,
            record_path=self.record,
        )
        self.assertEqual(result["rc"], 0)
        self.assertEqual((result["recorded"], result["uploaded"]), (2, 0))
        self.assertEqual([r.split()[0] for r in self.requests()], ["PUT"])

    def test_an_archive_that_does_not_hash_to_its_name_is_never_uploaded(self):
        self.archive("22cc22cc22cc22cc", content=b"truncated")
        stream = self.stream()
        for _ in range(repair_stream_publish.TRIES + 1):
            self.sweep(stream)
        self.assertEqual([r for r in self.requests() if r.startswith("PUT")], [])
        self.assertEqual(stream.summary()["mismatched"], repair_stream_publish.TRIES)
        self.assertIn("22cc22cc22cc22cc.ltar", stream.handled)
        # Completed meanwhile (the build was still writing it): uploaded once it hashes to its name.
        self.archive("33dd33dd33dd33dd", content=b"partial")
        self.sweep(stream)
        self.archive("33dd33dd33dd33dd")
        self.sweep(stream)
        self.assertEqual(
            [r for r in self.requests() if r.startswith("PUT")],
            [f"PUT {self.art('33dd33dd33dd33dd')} {repair_upload.ARTIFACT_TYPE}"],
        )

    def ready(self, stream) -> list[str]:
        directory = stream._artifacts()
        try:
            return [name for name, _ in stream.ready(directory)]
        finally:
            os.close(directory)

    def test_unsettled_symlinked_oversized_and_odd_names_are_skipped(self):
        self.archive("44ee44ee44ee44ee")
        target = self.root / "elsewhere.ltar"
        target.write_bytes(b"55ff55ff55ff55ff-archive")
        (self.pool / "artifacts" / "55ff55ff55ff55ff.ltar").symlink_to(target)
        (self.pool / "artifacts" / "notahash.ltar").write_bytes(b"x")
        (self.pool / "artifacts" / "66aa66aa66aa66aa.olean").write_bytes(b"66aa66aa66aa66aa")
        self.assertEqual(self.ready(self.stream(settle=3600)), [])
        self.assertEqual(self.ready(self.stream()), ["44ee44ee44ee44ee.ltar"])
        with mock.patch.object(repair_stream_publish, "MAX_ARCHIVE", 8):
            stream = self.stream()
            self.assertEqual(self.ready(stream), [])
            self.assertIn("44ee44ee44ee44ee.ltar", stream.handled)

    def test_a_symlinked_artifacts_directory_is_refused(self):
        # Candidate code can write the pool: it must not point the stream at another directory.
        elsewhere = self.root / "other-pool-artifacts"
        elsewhere.mkdir()
        (elsewhere / "77aa77aa77aa77aa.ltar").write_bytes(b"77aa77aa77aa77aa-archive")
        (self.pool / "artifacts").rmdir()
        (self.pool / "artifacts").symlink_to(elsewhere)
        stream = self.stream()
        with self.assertRaises(OSError):
            self.sweep(stream)
        self.assertEqual(self.requests(), [])

    def test_a_file_still_growing_is_read_on_a_later_pass(self):
        path = self.archive("88aa88aa88aa88aa")
        stream = self.stream()
        directory = stream._artifacts()
        self.addCleanup(os.close, directory)
        target = self.root / "copy.ltar"
        original = os.fstat

        def grown(fd):
            info = original(fd)
            return os.stat_result((*info[:6], 3, *info[7:]))  # it was 3 bytes when opened

        with mock.patch.object(repair_stream_publish.os, "fstat", grown):
            self.assertFalse(stream._copy(directory, path.name, target, time.monotonic() + 60))
        self.assertTrue(stream._copy(directory, path.name, target, time.monotonic() + 60))
        self.assertEqual(target.read_bytes(), path.read_bytes())

    def test_a_failed_put_is_tried_again_on_a_later_pass(self):
        self.archive("77bb77bb77bb77bb")
        stream = self.stream()
        self.sweep(stream, FAIL_PUT=self.art("77bb77bb77bb77bb"))
        self.assertEqual(stream.summary()["failed"], 1)
        self.assertNotIn("77bb77bb77bb77bb.ltar", stream.handled)
        self.requests()
        self.sweep(stream)
        self.assertIn(f"PUT {self.art('77bb77bb77bb77bb')} {repair_upload.ARTIFACT_TYPE}", self.requests())
        self.assertEqual(stream.summary()["uploaded"], 1)

    def test_the_thread_uploads_as_archives_appear_and_stops_without_waiting(self):
        stream = self.stream(interval=0.05).start()
        self.addCleanup(stream.stop)
        self.archive("88cc88cc88cc88cc")
        deadline = time.monotonic() + 30
        while stream.summary()["uploaded"] < 1 and time.monotonic() < deadline:
            time.sleep(0.05)
        summary = stream.stop()
        self.assertEqual(summary["uploaded"], 1)
        self.assertFalse(summary["running"])
        self.assertIn("stopped", (self.root / "logs" / "stream-publish.log").read_text())

    def test_errors_are_logged_and_the_stream_gives_up(self):
        def broken(paths):
            raise OSError("no helper")

        self.archive("99dd99dd99dd99dd")
        stream = self.stream(hasher=broken, interval=0.01).start()
        deadline = time.monotonic() + 30
        while stream.summary()["running"] and time.monotonic() < deadline:
            time.sleep(0.02)
        summary = stream.stop()
        self.assertFalse(summary["running"])
        self.assertEqual(summary["errors"], repair_stream_publish.FAILURES)
        self.assertIn("giving up", (self.root / "logs" / "stream-publish.log").read_text())


class StartFor(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.worktree = self.root / "worktree"
        (self.worktree / repair.LISTINGS_DIR).mkdir(parents=True)
        key = self.root / "key"
        key.write_text("id:secret\n")
        self.settings = repair_publish.Settings(url="https://repair-cache.example", key_file=key)

    def configure(self):
        repair_publish.write_early_settings(
            self.worktree,
            settings=self.settings,
            logdir=self.root / "logs",
            task_id="1",
            repository=REPO,
            lake=("lake",),
        )

    def test_nothing_starts_without_publication_settings(self):
        self.assertIsNone(repair_stream_publish.start_for(self.worktree, {}, self.root / "logs"))

    def test_the_switch_turns_it_off(self):
        self.configure()
        with mock.patch.dict(os.environ, {repair_stream_publish.SWITCH: "off"}):
            self.assertIsNone(repair_stream_publish.start_for(self.worktree, {}, self.root / "logs"))

    def test_configured_publication_starts_a_stream_on_the_pool(self):
        self.configure()
        pool = self.root / "pool"
        stream = repair_stream_publish.start_for(self.worktree, {"LAKE_CACHE_DIR": str(pool)})
        self.assertIsNotNone(stream)
        try:
            self.assertEqual(stream.pool, pool)
            self.assertEqual(stream.base, "https://repair-cache.example")
            self.assertEqual(stream.repository, REPO)
            self.assertEqual(stream.log_path, self.root / "logs" / repair_stream_publish.LOG)
        finally:
            stream.stop()


if __name__ == "__main__":
    unittest.main()
