"""Repair while the build still streams.

The first production repair spent its whole first ``lake build --iofail`` pass collecting errors
before touching anything. Here the worker runs that build itself, in the background, in the task's
worktree: the log goes to ``.tauceti-repair/build.log``, the worker tails it and appends each compiler
error to ``.tauceti-repair/errors.jsonl`` as it appears (module, file, line, column, the message with
its continuation lines, and the member whose squash commit last touched the file; Lake's unlocated
"bad import" and missing-source errors at line 1, column 0, the latter with ``moved`` when git
finds which commit moved or deleted the file), and
``.tauceti-repair/build.lock`` exists while the build runs. The agent is launched at the first error,
or when the build ends, whichever comes first, with a "Build in progress" prompt section naming the
files and the rule that exactly one ``lake build`` runs at a time: no build of its own while the lock
exists, and ``.tauceti-repair/build <Module> ...`` (``repair_tools``) for a scoped build once the lock
is free. When the build ends the worker appends a ``build finished, exit N, M errors total`` line to
the error list and removes the lock. With worker-owned verification, the agent returns after
scoped checks and the worker runs the final full suite; other callers retain the agent's final
whole-library build advice. When the build is green and the worker gave it an ``audit`` callable
(``repair_audit.check``), staging's audits and lints run before the lock is
released, and their findings are appended to the error list like compiler errors (``kind`` ``audit`` or
``lint``, ``module``, ``file``, ``message``, ``member``, ``commit``). The lock is ``repair_tools``'s, the one the agent's build script takes, and
the build runs in ``repair_sandbox``'s offline sandbox like every build of the worker. With a
``source_lints`` callable (``repair_audit.source_lints``) the worker also runs the checks' style and
dot-notation lints, which need no build, as the build starts, and appends their findings the same way
(decision 292, option D): the agent sees them in the error list during its session instead of in the
worker's first check run after it returns. The build is finished only once they are done.

Lake from v4.37.0-rc1 (https://github.com/leanprover/lean4/pull/16457) fails a module whose source
file changed while Lean compiled it, which here means the agent edited it under the running build.
That is no compile error: the list gets a ``kind`` ``rerun`` entry (``module``, ``file``, ``message``,
no member), kept out of the errors, and the agent is told to rebuild the module with the scoped build.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Iterable
from pathlib import Path

from tauceti_queue import repair, repair_sandbox, repair_tools
from tauceti_queue.diagnostics import (
    ANSI,
    BAD_IMPORT,
    LAKE,
    MISSING_FILE,
    MISSING_MESSAGE,
    NO_SUCH_FILE,
    PATH,
    RUNNING,
    SOURCE,
    STAMP,
    module_of,
    path_of,
)

BUILD_LOG = "build.log"
ERRORS_FILE = "errors.jsonl"
LOCK_FILE = repair_tools.LOCK_DIR
POLL_SECONDS = 0.25
MAX_MESSAGE = 4000
MOVED_SECONDS = 20.0  # the longest one build's error list waits, in total, for where missing modules went
# Lines that end an error's continuation: a job line, another located message, a Lake summary.
JOB_LINE = re.compile(r"^(?:[✔✖⚠ℹ✓×!]\s*)?\[\d+/\d+\] ")
LOCATED = re.compile(r"^(?:(?:error|warning|info|trace): )?\S+\.lean:\d+:\d+:")
PREFIXED = re.compile(r"^(?:error|warning|info|trace|Error|Warning):")
SUMMARY = ("Some required targets logged failures:", "Build completed", "Build failed", "$ ", "- TauCeti.")
# Lake's error for a module whose source changed while Lean compiled it (lean4 #16457, in
# v4.37.0-rc1's ``Module.buildLean``), three lines with the absolute source path in the middle:
#   error: module source file:
#      /path/to/worktree/TauCeti/A.lean
#   changed since build began; rerun the build
CHANGED_HEAD = "error: module source file:"
CHANGED_TAIL = "changed since build began; rerun the build"
RERUN = "rerun"
# Lake's errors for modules it could not read, which name no line (``diagnostics.BAD_IMPORT``,
# ``RUNNING``, ``NO_SUCH_FILE`` and ``MISSING_FILE``). Neither stops the build, which ends with only the
# summary's failed targets naming them, so they are recorded at line 1, column 0 of the file with
# ``unlocated`` set, so two of them in one file stay apart.


class ErrorParser:
    """Compiler errors of a ``lake build`` log, fed line by line. ``feed`` returns the errors the line
    completes (an error is complete when the next line is not part of its message); ``finish`` closes
    the last one at the end of the log. Lake's "changed since build began" errors are returned as
    ``kind`` ``rerun`` entries and collected in ``reruns``, not ``errors``; ``root`` (the worktree the
    build ran in) makes their absolute paths relative."""

    def __init__(self, root: Path | None = None) -> None:
        self.errors: list[dict] = []
        self.reruns: list[dict] = []
        self._open: dict | None = None
        self._seen: set[tuple] = set()
        self._roots = [] if root is None else list(dict.fromkeys([Path(root), Path(root).resolve()]))
        self._changed: list[str] | None = None  # the lines after CHANGED_HEAD, while one is being read
        self._running: str | None = None  # the module of the last `Running` job line
        self._missing = False  # the last line was NO_SUCH_FILE

    def feed(self, raw: str) -> list[dict]:
        line = STAMP.sub("", ANSI.sub("", raw.rstrip("\r\n").lstrip("﻿")))
        if self._changed is not None:
            if not self._changed and line.strip():
                self._changed.append(line.strip())
                return []
            path, self._changed = (self._changed or [None])[0], None
            if path is not None and line.strip() == CHANGED_TAIL:
                return self._rerun(path)
            # Not the expected shape: read the line as any other.
        if self._missing:
            self._missing = False
            missing = MISSING_FILE.match(line)
            path = self._missing_path(missing.group(1)) if missing else None
            if path is not None:
                return self._unlocated(path, MISSING_MESSAGE)
            # Not the expected shape: read the line as any other.
        if JOB_LINE.match(line):
            running = RUNNING.match(line)
            self._running = running.group(1) if running else None
        if line.rstrip() == CHANGED_HEAD:
            closed = self._close()
            self._changed = []
            return closed
        if line.rstrip() == NO_SUCH_FILE:
            self._missing = True
            return self._close()
        bad = BAD_IMPORT.match(line)
        if bad:
            return self._unlocated(bad.group(1), bad.group(2))
        source = SOURCE.match(line) or LAKE.match(line)
        if source and len(source.group(1)) <= 512:
            closed = self._close()
            path = source.group(1)
            self._open = {
                "module": module_of(path),
                "file": path,
                "line": int(source.group(2)),
                "column": int(source.group(3)),
                "message": line[source.end() :].strip(),
            }
            return closed
        if self._open is None:
            return []
        if (
            not line.strip()
            or JOB_LINE.match(line)
            or LOCATED.match(line)
            or PREFIXED.match(line)
            or any(line.startswith(s) for s in SUMMARY)
        ):
            return self._close()
        if len(self._open["message"]) < MAX_MESSAGE:
            self._open["message"] = (self._open["message"] + "\n" + line.rstrip())[:MAX_MESSAGE]
        return []

    def finish(self) -> list[dict]:
        return self._close()

    def _rerun(self, printed: str) -> list[dict]:
        path = printed
        for root in self._roots:
            try:
                path = Path(printed).relative_to(root).as_posix()
                break
            except ValueError:
                continue
        path = path.removeprefix("./")
        if ("rerun", path) in self._seen:
            return []
        self._seen.add(("rerun", path))
        entry = {
            "kind": RERUN,
            "module": module_of(path) if re.fullmatch(PATH, path) else None,
            "file": path,
            "message": f"module source file {path} {CHANGED_TAIL}",
        }
        self.reruns.append(entry)
        return [entry]

    def _missing_path(self, printed: str) -> str | None:
        """The project path of a missing file Lake printed (absolute, in the build's worktree), or None
        when it is no project module: relative to a root, or else the path of the `Running` module."""
        for root in self._roots:
            try:
                path = Path(printed).relative_to(root).as_posix()
            except ValueError:
                continue
            return path if re.fullmatch(PATH, path) else None
        if self._running is not None and printed.endswith("/" + path_of(self._running)):
            return path_of(self._running)
        return None

    def _unlocated(self, path: str, message: str) -> list[dict]:
        closed = self._close()
        if ("unlocated", path, message) in self._seen:
            return closed
        self._seen.add(("unlocated", path, message))
        error = {"module": module_of(path), "file": path, "line": 1, "column": 0, "message": message, "unlocated": True}
        self.errors.append(error)
        return [*closed, error]

    def _close(self) -> list[dict]:
        error, self._open = self._open, None
        if error is None:
            return []
        key = (error["file"], error["line"], error["column"])
        if key in self._seen:
            return []
        self._seen.add(key)
        self.errors.append(error)
        return [error]


def parse_errors(lines: Iterable[str]) -> list[dict]:
    parser = ErrorParser()
    for line in lines:
        parser.feed(line)
    parser.finish()
    return parser.errors


class StreamingBuild:
    """One background ``lake build --iofail`` in ``worktree`` with its log, error list and lock in
    ``directory`` (the worktree's ``.tauceti-repair``). ``chain`` (``repair.ChainCommit`` records,
    oldest first) and ``repository`` attribute each error to the member whose squash commit last
    touched the file. ``ready`` is set at the first error or at the end of the build; ``finished``
    when the build has ended and the lock is gone. ``copy_log_to`` receives the whole log afterwards
    (the worktree is removed when the task ends)."""

    def __init__(
        self,
        worktree: Path,
        directory: Path,
        env: dict,
        *,
        chain: list,
        repository: str,
        lake: tuple[str, ...] = ("lake",),
        timeout: float | None = None,
        copy_log_to: Path | None = None,
        audit=None,
        source_lints=None,
    ) -> None:
        self.worktree = worktree
        # Called once as the build starts, beside it; ``repair_audit.source_lints``'s record.
        self.source_lints = source_lints
        self.source_lint_record: dict | None = None
        self._source_lint_thread: threading.Thread | None = None
        # Called once a green build ends, holding the lock, with ``cancel`` the event `stop` sets (which ends
        # a wait for the host's heavy-check lock); ``repair_audit.check``'s record.
        self.audit = audit
        self.findings: list[dict] = []  # its audit and lint findings
        self.audit_record: dict | None = None
        self.directory = directory
        self.env = env
        self.chain = chain
        self.repository = repository
        self.lake = tuple(lake)
        self.timeout = timeout
        self.copy_log_to = copy_log_to
        self.log_path = directory / BUILD_LOG
        self.errors_path = directory / ERRORS_FILE
        self.lock_path = directory / LOCK_FILE
        self.ready = threading.Event()
        self.finished = threading.Event()
        self.errors: list[dict] = []
        self.reruns: list[dict] = []  # modules Lake did not build because their source changed meanwhile
        self.rc: int | None = None
        self.timed_out = False
        self.started_at: float | None = None
        self.seconds: float | None = None
        self._process: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._owners: dict[str, dict] = {}
        self._moved_seconds = MOVED_SECONDS  # what is left for `_moved`

    # -- lifecycle --------------------------------------------------------------------------------

    def start(self) -> StreamingBuild:
        self.directory.mkdir(parents=True, exist_ok=True)
        self.errors_path.write_text("")
        repair_tools.take_lock(self.lock_path, log=lambda *a, **k: None)
        from tauceti_queue import repair_stream_publish
        from tauceti_queue.repair_publish import build_flags

        self._archive_stream = None
        argv = [*self.lake, "build", *build_flags(self.worktree)]
        self.started_at = time.monotonic()
        with self.log_path.open("wb") as handle:
            handle.write(f"$ {' '.join(argv)}\n".encode())
            try:
                # CI's offline bwrap sandbox, as every build the worker runs (``repair_sandbox``).
                self._process = subprocess.Popen(
                    repair_sandbox.sandboxed_lake(argv, self.worktree, self.env),
                    cwd=self.worktree,
                    env=self.env,
                    stdout=handle,
                    stderr=subprocess.STDOUT,
                )
            except OSError as error:
                handle.write(f"{error}\n".encode())
                self._end(127)
                return self
        # Upload each module's archive as the build writes it (repair_stream_publish); stopped in `_end`.
        self._archive_stream = repair_stream_publish.start_for(self.worktree, self.env)
        if self.source_lints is not None:
            self._source_lint_thread = threading.Thread(
                target=self._run_source_lints, name="repair-stream-source-lints", daemon=True
            )
            self._source_lint_thread.start()
        self._thread = threading.Thread(target=self._tail, name="repair-stream-build", daemon=True)
        self._thread.start()
        return self

    def wait_for_agent(self, cancel: threading.Event, poll: float = 0.5) -> bool:
        """Block until the first error or the end of the build; False when ``cancel`` was set first."""
        while not self.ready.wait(poll):
            if cancel.is_set():
                return False
        return True

    def stop(self, timeout: float = 30.0) -> None:
        """End the build if it is still running (the task is over or interrupted) and release the lock."""
        self._stop.set()
        process = self._process
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(10)
            except subprocess.TimeoutExpired:
                process.kill()
        if self._thread is not None:
            self._thread.join(timeout)
        if self._source_lint_thread is not None:
            # ``_stop`` cancels them (their sandboxes are killed), so this join is short.
            self._source_lint_thread.join()
        if not self.finished.is_set():
            self._end(process.returncode if process is not None and process.returncode is not None else -1)

    # -- the record -------------------------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self.started_at is not None and not self.finished.is_set()

    @property
    def failed_modules(self) -> list[str]:
        return list(dict.fromkeys(e["module"] for e in self.errors))

    def summary(self) -> dict:
        return {
            "log": str(self.log_path),
            "errors_file": str(self.errors_path),
            "errors": len(self.errors),
            "failed_modules": self.failed_modules,
            "reruns": [e["module"] or e["file"] for e in self.reruns],
            "findings": len(self.findings),
            "audit": self.audit_record,
            **({"source_lints": self.source_lint_record} if self.source_lints is not None else {}),
            "rc": self.rc,
            "timed_out": self.timed_out,
            "finished": self.finished.is_set(),
            "seconds": self.seconds,
        }

    def prompt_section(self, *, worker_verifies: bool = False) -> list[str]:
        directory = self.directory.name
        count = len(self.errors)
        errors = f"{count} error{'s' if count != 1 else ''}"
        if self.finished.is_set():
            status = (
                f"The whole-library `lake build --iofail` the worker started in this worktree has finished: exit "
                f"{self.rc}, {errors}" + (" (it hit the worker's time limit)" if self.timed_out else "") + "."
            )
        else:
            status = (
                "The whole-library `lake build --iofail` is running in the background in this worktree, started by "
                f"the worker; it has reported {errors} so far and keeps going on the rest of the library."
            )
        return [
            "",
            "## Build in progress",
            "",
            status
            + f" Its log is `{directory}/{BUILD_LOG}` and its error list is `{directory}/{ERRORS_FILE}`, one JSON "
            "object per line with `module`, `file`, `line`, `column`, `message` (continuation lines included), "
            "`member` (the PR whose squash commit last touched the file) and `commit`. The entry of a source file "
            "that is missing may have `moved`: which commit moved or deleted it, and where to. Both grow while the build "
            "runs, so read the error list again before deciding what is left. When the build ends, the worker "
            f"appends a `build finished, exit N, M errors total` line to the error list and removes `{directory}/{LOCK_FILE}`; "
            + (
                "after a green build it runs the assigned audits and lints and appends their findings to the same list."
                if self.audit is not None
                else "Full audits and lint run in staging."
            )
            + (
                " As the build started, the worker also ran the style lint and the dot-notation lint on this chain "
                "(they need no build); their findings are in the same list with `kind` `lint`, and the worker's "
                "checks after your session run them again. Fix a finding in a module the build has already "
                "passed, or once the lock is free, and check it with the scoped build."
                if self.source_lints is not None
                else ""
            ),
            "",
            f"An entry with `kind` `{RERUN}` is not a compile error: Lake did not build that module because its file "
            "changed while it was compiling it (an edit made during the build), so its result is unknown; once the "
            f"lock is free, check it with `{directory}/{repair_tools.BUILD_FILE} --dependents <Module>`, since the "
            "build also skipped the modules importing it.",
            "",
            "Start on the modules that have already failed while the build goes on; they are in the error list, and "
            "the running build will not revisit them. Edit only modules that have already failed: a module the build "
            "has not reached yet would be compiled with a half-made edit. Exactly one `lake build` runs at a time: do "
            f"not start your own `lake build` while `{directory}/{LOCK_FILE}` exists. `{directory}/{repair_tools.BUILD_FILE} "
            "<Module> ...` waits for the lock to be free, builds only the named modules (`--dependents` adds the modules "
            "importing them) and returns Lake's exit status, so a fix is checked in seconds rather than by rerunning the "
            "whole library. "
            + (
                "Return after the scoped checks; the worker completes its assigned verification before submission."
                if worker_verifies
                else "The same command with no modules runs the whole library with `--iofail`. The verdict is "
                "still your own whole-library `lake build --iofail` after your fixes, once the lock is free."
            ),
        ]

    def annotate(self, prompt: str, *, worker_verifies: bool = False) -> str:
        """The prompt with the Build in progress section before the local verification section."""
        section = "\n".join(self.prompt_section(worker_verifies=worker_verifies))
        marker = "\n## Verifying locally"
        at = prompt.find(marker)
        if at < 0:
            return prompt.rstrip("\n") + "\n" + section + "\n"
        return prompt[:at] + section + "\n" + prompt[at:]

    # -- the tail ---------------------------------------------------------------------------------

    def _tail(self) -> None:
        parser = ErrorParser(root=self.worktree)
        process = self._process
        assert process is not None
        deadline = None if self.timeout is None else time.monotonic() + self.timeout
        fd = os.open(self.log_path, os.O_RDONLY)
        buffer = b""
        try:
            while True:
                chunk = os.read(fd, 1 << 16)
                if chunk:
                    buffer += chunk
                    *lines, buffer = buffer.split(b"\n")
                    for line in lines:
                        self._record(parser.feed(line.decode("utf-8", errors="replace")))
                    continue
                if process.poll() is not None or self._stop.is_set():
                    break
                if deadline is not None and time.monotonic() > deadline:
                    self.timed_out = True
                    process.kill()
                    process.wait()
                    break
                time.sleep(POLL_SECONDS)
            # The process has ended; take whatever it wrote after the last read.
            while True:
                chunk = os.read(fd, 1 << 16)
                if not chunk:
                    break
                buffer += chunk
            if buffer:
                *lines, buffer = buffer.split(b"\n")
                for line in [*lines, buffer]:
                    if line:
                        self._record(parser.feed(line.decode("utf-8", errors="replace")))
            self._record(parser.finish())
            if (
                self.audit is not None
                and not self.timed_out
                and not self._stop.is_set()
                and process.wait() == 0
                and not self.errors
            ):
                if self._source_lint_thread is not None:
                    self._source_lint_thread.join()  # the checks run the same lints: never two at once
                self._run_audit()
        finally:
            os.close(fd)
            if process.poll() is None:
                process.wait()
            if self._source_lint_thread is not None:
                self._source_lint_thread.join()  # their findings belong to the build's record
            self._end(124 if self.timed_out else process.returncode)

    def _record(self, errors: list[dict]) -> None:
        if not errors:
            return
        for error in errors:  # before the lock: git may be slow
            if error["message"] == MISSING_MESSAGE and (moved := self._moved(error["file"])):
                error["moved"] = moved
        with self._lock:
            with self.errors_path.open("a") as handle:
                for error in errors:
                    if error.get("kind") == RERUN:  # an edit during the build, not a member's error
                        self.reruns.append(error)
                    else:
                        error.update(self._owner(error["file"]))
                        self.errors.append(error)
                    handle.write(json.dumps(error) + "\n")
        self.ready.set()

    def _run_audit(self) -> None:
        try:
            record = self.audit(cancel=self._stop)
        except Exception as error:  # the build's own record must still be finished
            self.audit_record = {"status": "unavailable", "reason": f"{type(error).__name__}: {error}"}
            return
        self.audit_record = {k: v for k, v in record.items() if k != "diagnostics"}
        self._add_findings(list(record.get("diagnostics") or []))

    def _run_source_lints(self) -> None:
        try:
            record = self.source_lints(cancel=self._stop)
        except Exception as error:  # the build goes on without them; the checks run them again
            self.source_lint_record = {"status": "unavailable", "reason": f"{type(error).__name__}: {error}"}
            return
        self.source_lint_record = {k: v for k, v in record.items() if k != "diagnostics"}
        self._add_findings(list(record.get("diagnostics") or []))

    def _add_findings(self, found: list[dict]) -> None:
        """Append check findings to the error list, leaving out one already there: the checks after a green
        build run the session-start lints again, and an unfixed finding would be listed twice."""
        from tauceti_queue import repair_audit

        with self._lock:
            if self.finished.is_set():
                return  # the build's record is closed (a stopped task); nothing is appended after its end line
            seen = {(f.get("kind"), f.get("module"), f.get("message")) for f in self.findings}
            found = [f for f in found if (f.get("kind"), f.get("module"), f.get("message")) not in seen]
            repair_audit.append_errors(self.directory, found, owner=self._owner)
            self.findings += found
        if found:
            self.ready.set()  # something to fix: launch the agent now if no compiler error has yet

    def _moved(self, path: str) -> str | None:
        """Which commit moved or deleted the missing source ``path``, and where to, as the prompt says it
        (``repair.removal_text``). None when no commit did, or when the lookup fails or the build's
        ``MOVED_SECONDS`` run out: the error is then listed without it."""
        started = time.monotonic()
        try:
            return repair.removal_text(self.worktree, self.chain, path, started + self._moved_seconds)
        except Exception:
            return None
        finally:
            self._moved_seconds -= time.monotonic() - started

    def _owner(self, path: str) -> dict:
        """The member whose squash commit last touched ``path``: ``member`` (``owner/repo#N``) and ``commit``."""
        if path in self._owners:
            return self._owners[path]
        record: dict = {"member": None, "commit": None}
        if self.chain:
            try:
                sha = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(self.worktree),
                        "log",
                        "-1",
                        "--format=%H",
                        f"{self.chain[0].parent}..{self.chain[-1].sha}",
                        "--",
                        path,
                    ],
                    text=True,
                    capture_output=True,
                    check=False,
                ).stdout.strip()
            except OSError:
                sha = ""
            for commit in self.chain:
                if sha and commit.sha == sha:
                    record = {
                        "member": f"{self.repository}#{commit.pr}" if commit.pr is not None else None,
                        "commit": sha,
                    }
                    break
        self._owners[path] = record
        return record

    def _end(self, rc: int | None) -> None:
        stream = getattr(self, "_archive_stream", None)
        if stream is not None:
            self._archive_stream = None
            self.stream_publication = stream.stop(wait=0)
        with self._lock:
            if self.finished.is_set():
                return
            self.rc = rc
            self.seconds = round(time.monotonic() - self.started_at, 1) if self.started_at is not None else None
            count = len(self.errors)
            found = len(self.findings)
            suffix = f", {found} audit or lint finding{'s' if found != 1 else ''}" if found else ""
            reruns = len(self.reruns)
            if reruns:
                suffix += f", {reruns} module{'s' if reruns != 1 else ''} to rerun (changed during the build)"
            try:
                with self.errors_path.open("a") as handle:
                    handle.write(
                        json.dumps(
                            {
                                "event": "build_finished",
                                "exit": rc,
                                "errors": count,
                                **({"findings": found} if found else {}),
                                **({"reruns": reruns} if reruns else {}),
                                "timed_out": self.timed_out,
                                "message": f"build finished, exit {rc}, {count} error{'s' if count != 1 else ''} total"
                                + suffix,
                            }
                        )
                        + "\n"
                    )
            except OSError:
                pass
            shutil.rmtree(self.lock_path, ignore_errors=True)
            if self.copy_log_to is not None:
                try:
                    self.copy_log_to.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(self.log_path, self.copy_log_to)
                except OSError:
                    pass
            self.finished.set()
            self.ready.set()


def start_build(
    worktree: Path,
    directory: Path,
    env: dict,
    *,
    chain: list,
    repository: str,
    lake: tuple[str, ...] = ("lake",),
    timeout: float | None = None,
    copy_log_to: Path | None = None,
    audit=None,
    source_lints=None,
) -> StreamingBuild:
    """Start the streaming build; the caller waits with ``wait_for_agent`` and ends it with ``stop``.
    ``audit`` (no arguments, returning ``repair_audit.check``'s record) runs after a green build, and
    ``source_lints`` (no arguments, returning ``repair_audit.source_lints``'s record) as it starts."""
    return StreamingBuild(
        worktree,
        directory,
        env,
        chain=chain,
        repository=repository,
        lake=lake,
        timeout=timeout,
        copy_log_to=copy_log_to,
        audit=audit,
        source_lints=source_lints,
    ).start()
