"""Upload a verification build's archives while the build runs.

Kim, 2 Dec 2026: "as soon as we have the oleans available (even as they are being made!!!) they
should be uploaded". The final native build (``lake build --rehash -o``, ``repair_publish.build_flags``)
packs each module's outputs into a content-addressed ``<hash>.ltar`` in the Lake cache as soon as the
module is built, not at the end: the batch pool's ``artifacts`` directory grows through the build.
Without this, publication (``repair_publish.start_early``) uploaded every new archive only after the
build and its output check, which on a Mathlib bump is the whole library (batch 1492's repair 1867
built about 120,000 jobs).

``ArchiveStream`` runs beside that build, in one background thread of the worker, every ``INTERVAL``
seconds:

* it lists the pool's ``*.ltar`` written since the build started (regular files only, unchanged for
  ``SETTLE`` seconds), skipping those it already handled;
* copies each into a private directory, so the bytes it checks are the bytes it sends (the pool is
  writable by later sandboxed builds, decision 202), and hashes the copies with Lake's own hash
  (``repair_outputs.native_hashes``); a copy whose hash is not its name (a file still being written,
  or damaged) is not uploaded and is tried again on a later pass, up to ``TRIES`` times;
* uploads the copies the bucket lacks exactly as publication does (``repair_upload.put_missing``: the
  host's upload record, then a HEAD, then a PUT), so the final publication finds them in the record
  and uploads only the map and the archives the stream did not reach.

It uploads archives only, never a revision map: an archive is inert until a map names one, and the map
is still published only after the build passed and every output matched its trace
(``repair_publish.freeze_outputs``), so what consumers restore is unchanged. The archive URLs are the
ones the final publication uses (content-addressed, under the repair namespace).

It never slows or fails the build: one thread, one chunk of at most ``repair_upload.CHUNK`` archives in
flight, curl at the publisher's niceness, and every error is logged and counted; after ``FAILURES``
failed passes in a row it stops. ``stop`` does not wait for an upload in flight (the thread finishes its
chunk on its own), so the verification proceeds at once. ``TAUCETI_REPAIR_STREAM_PUBLISH=off`` turns it
off.
"""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

from tauceti_queue import repair_upload

INTERVAL = 15.0  # seconds between passes
SETTLE = 2.0  # seconds an archive must be unchanged before it is read
TRIES = 3  # passes an archive whose copy does not hash to its name is tried again
FAILURES = 5  # failed passes in a row before the stream gives up
SWITCH = "TAUCETI_REPAIR_STREAM_PUBLISH"  # "off" disables streaming
LOG = "stream-publish.log"


class ArchiveStream:
    """Upload the archives a running build writes to ``pool`` (the Lake cache), while it runs."""

    def __init__(
        self,
        *,
        pool: Path,
        base: str,
        repository: str,
        key: str,
        hasher: Callable[[list[Path]], dict[str, str]],
        log_path: Path,
        record_path: Path | None,
        env: dict | None = None,
        prefix: tuple[str, ...] = (),
        interval: float = INTERVAL,
        settle: float = SETTLE,
        chunk_timeout: float = 1800.0,
        since: float | None = None,
    ) -> None:
        self.pool = pool
        self.base = base
        self.repository = repository
        self.key = key
        self.hasher = hasher
        self.log_path = log_path
        self.record_path = record_path
        self.env = dict(os.environ) if env is None else env
        self.prefix = prefix
        self.interval = interval
        self.settle = settle
        self.chunk_timeout = chunk_timeout
        self.since = (time.time() if since is None else since) - 5.0  # mtime resolution and clock skew
        self.handled: set[str] = set()  # archive names uploaded, already present, or given up on
        self.tries: dict[str, int] = {}
        self.counts = {"seen": 0, "uploaded": 0, "present": 0, "recorded": 0, "mismatched": 0, "failed": 0, "passes": 0}
        self.errors = 0
        self.last_error: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def log(self, message: str) -> None:
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a") as handle:
                handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message.rstrip()}\n")
        except OSError:
            pass

    def start(self) -> ArchiveStream:
        self.log(f"streaming the archives of {self.pool / 'artifacts'} to {self.base} as the build writes them")
        self._thread = threading.Thread(target=self._run, name="repair-stream-publish", daemon=True)
        self._thread.start()
        return self

    def stop(self, wait: float = 5.0) -> dict:
        """Stop after the pass in flight (waiting at most ``wait`` seconds) and summarise."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(wait)
        return self.summary()

    def summary(self) -> dict:
        with self._lock:
            summary = dict(self.counts)
        summary.update(
            running=bool(self._thread and self._thread.is_alive()),
            errors=self.errors,
            last_error=self.last_error,
            log=str(self.log_path),
        )
        return summary

    def _run(self) -> None:
        record = None
        try:
            record = repair_upload.UploadRecord(self.record_path) if self.record_path is not None else None
            while not self._stop.is_set():
                try:
                    self.sweep(record)
                    self.errors = 0
                except Exception as error:  # the stream never affects the build: log, count, carry on
                    self.errors += 1
                    self.last_error = f"{type(error).__name__}: {error}"
                    self.log(f"pass failed ({self.errors} in a row): {self.last_error}")
                    if self.errors >= FAILURES:
                        self.log("giving up; the final publication uploads what the stream did not")
                        return
                self._stop.wait(self.interval)
        finally:
            if record is not None:
                record.close()
            with self._lock:
                counts = dict(self.counts)
            self.log(f"stopped: {counts}")

    def ready(self) -> list[Path]:
        """The pool's archives written since the build started, settled, not yet handled."""
        directory = self.pool / "artifacts"
        now = time.time()
        found = []
        try:
            entries = list(os.scandir(directory))
        except FileNotFoundError:
            return []
        for entry in entries:
            name = entry.name
            if not name.endswith(".ltar") or name in self.handled or len(name) != len("0123456789abcdef.ltar"):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_mtime < self.since or now - info.st_mtime < self.settle:
                continue
            found.append(Path(entry.path))
        return sorted(found)

    def sweep(self, record=None) -> None:
        """One pass: every ready archive, in chunks."""
        ready = self.ready()
        with self._lock:
            self.counts["passes"] += 1
        for start in range(0, len(ready), repair_upload.CHUNK):
            if self._stop.is_set():
                return
            self._send(ready[start : start + repair_upload.CHUNK], record)

    def _send(self, archives: list[Path], record) -> None:
        with tempfile.TemporaryDirectory(prefix="repair-stream-publish-") as scratch:
            copies: dict[Path, Path] = {}
            for archive in archives:
                copy = Path(scratch) / archive.name
                try:
                    fd = os.open(archive, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    with os.fdopen(fd, "rb") as source:
                        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                            continue
                        with copy.open("wb") as target:
                            shutil.copyfileobj(source, target)
                except OSError:
                    continue
                copies[archive] = copy
            hashes = self.hasher(list(copies.values())) if copies else {}
            items = []
            for archive, copy in copies.items():
                name = archive.name
                if hashes.get(str(copy)) == name.removesuffix(".ltar"):
                    items.append(
                        (repair_upload.artifact_url(self.base, self.repository, name.removesuffix(".ltar")), copy, name)
                    )
                    continue
                self.tries[name] = self.tries.get(name, 0) + 1
                with self._lock:
                    self.counts["mismatched"] += 1
                if self.tries[name] >= TRIES:
                    self.handled.add(name)
                    self.log(f"not uploading {name}: its bytes do not hash to its name after {TRIES} tries")
            with self._lock:
                self.counts["seen"] += len(items)
            if not items:
                return
            urls = [url for url, _, _ in items]
            known = record.known(urls) if record is not None else set()
            with self._lock:
                self.counts["recorded"] += len(known)
            self.handled.update(name for url, _, name in items if url in known)
            pending = [(url, copy) for url, copy, _ in items if url not in known]
            if not pending:
                return
            curl = repair_upload.Curl(
                self.key, self.env, self.log, deadline=time.monotonic() + self.chunk_timeout, prefix=self.prefix
            )
            sent = repair_upload.put_missing(curl, record, pending)
            failed = sent["failed"]
            with self._lock:
                for count in ("recorded", "present", "uploaded"):
                    self.counts[count] += sent[count]
                self.counts["failed"] += len(failed)
            self.handled.update(name for url, _, name in items if url not in failed)
            for url, _, name in items:
                if url in failed:
                    self.tries[name] = self.tries.get(name, 0) + 1
                    if self.tries[name] >= TRIES:
                        self.handled.add(name)  # the final publication tries it again
            self.log(
                f"{len(items)} archives: {len(known) + sent['recorded']} in the host record, {sent['present']} present, "
                f"{sent['uploaded']} uploaded, {len(failed)} failed"
            )


def start_for(worktree: Path, env: dict, logdir: Path | None = None) -> ArchiveStream | None:
    """An ``ArchiveStream`` for a native build in ``worktree`` that writes an output map, started; None
    when publication is not configured for it (no output map, ``repair_publish.build_flags``), streaming
    is off, or anything needed is missing. ``logdir`` defaults to the task's log directory from the
    publication settings. Never raises."""
    from tauceti_queue import repair, repair_outputs, repair_publish

    try:
        if (os.environ.get(SWITCH) or "").strip().lower() in repair_publish.FALSE:
            return None
        if "-o" not in repair_publish.build_flags(worktree):
            return None
        config = repair_publish._read(worktree / repair.LISTINGS_DIR / repair_publish.EARLY_SETTINGS)
        settings = repair_publish.Settings.from_json(config["settings"])
        if settings.disabled_reason() or not config.get("repository"):
            return None
        key = settings.key()
        if not key:
            return None
        host_env = dict(os.environ)
        return ArchiveStream(
            pool=repair_outputs.cache_dir(worktree, env),
            base=str(settings.upload_base),
            repository=str(config["repository"]),
            key=key,
            hasher=lambda paths: repair_outputs.native_hashes(worktree, env, paths),
            log_path=(logdir if logdir is not None else Path(config["logdir"])) / LOG,
            record_path=settings.record_path(),
            env=host_env,
            prefix=tuple(repair_publish.niced([], repair_publish.NICE, host_env)),
        ).start()
    except Exception as error:
        repair_publish.log(f"streaming publication unavailable: {type(error).__name__}: {error}")
        return None
