"""Follow a macOS worker wrapper's descendants, so a new loop does not overlap an earlier one's commands.

On Linux, a fleet worker's transient scope (worker_scopes) and, within a round, the launcher's child
subreaper (process_guard) contain such commands. macOS has neither. A command that leaves
the loop's process group (setsid, a daemonising tool) survives the loop, and a retried loop would
start in the same checkout while it is still writing.

This module only observes. Every sample walks parent links down from the wrapper and from the
processes already seen, and remembers each process by PID and start time, so a reused PID is never
mistaken for it. The identities are saved next to the slot's lock, so a later wrapper for the same
worker can wait for the same processes. Observation has gaps: a process whose parent exits between
two samples is reparented to launchd before it is seen, and is not followed. A long-lived process
the loop started, such as a daemon other programs share, is followed too and holds the worker until
it exits. Nothing here signals or kills anything, so a process that is never seen, or that the
operator does not stop, can keep running and writing.
"""

from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path

from .runtime_status import atomic_json, read_json

PROC_PPID_ONLY = 6  # <sys/proc_info.h>
# Bounds the work of one sample. A tree larger than this is only partly followed.
LIMIT = 1024


class Survivors:
    def __init__(self, path: Path):
        import psutil  # A macOS-only dependency.

        self._psutil = psutil
        self.path = path
        self._root = psutil.Process(os.getpid())
        self._seen: set = set()
        self._saved: set | None = None
        self._listpids = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_listpids
        self._listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
        self._listpids.restype = ctypes.c_int

    @classmethod
    def create(cls, path: Path) -> Survivors | None:
        """A tracker on macOS, else None. Failing to set one up never prevents a launch."""
        if sys.platform != "darwin":
            return None
        try:
            return cls(path)
        except (ImportError, OSError, AttributeError):
            return None

    def pids(self) -> list[int]:
        return sorted(process.pid for process in self._seen)

    def restore(self) -> None:
        """Follow again the processes a previous wrapper for this slot saved, if they still run."""
        records = read_json(self.path).get("commands")
        if not isinstance(records, list):
            return
        for record in records[:LIMIT]:
            if not (isinstance(record, list) and len(record) == 2):
                continue
            pid, started = record
            if type(pid) is not int or pid <= 1 or pid == self._root.pid or not isinstance(started, float):
                continue
            try:
                process = self._psutil.Process(pid)
                if process.create_time() == started and self._alive(process):
                    self._seen.add(process)
            except (self._psutil.Error, OSError):
                continue
        self._saved = None  # The next sample rewrites the file, or removes it when nothing is left.

    def describe(self, limit: int = 5) -> str:
        """`name (pid N)` for the first few observed processes, for status and logs."""
        shown = []
        for process in sorted(self._seen, key=lambda process: process.pid)[:limit]:
            try:
                name = process.name()
            except (self._psutil.Error, OSError):
                name = "?"
            shown.append(f"{name} (pid {process.pid})")
        return ", ".join(shown) + (", ..." if len(self._seen) > limit else "")

    def sample(self) -> bool:
        """Update the observed set and save it. True while any observed process still runs."""
        psutil = self._psutil
        for process in tuple(self._seen):
            try:
                if not self._alive(process):
                    self._seen.discard(process)
            except psutil.NoSuchProcess:
                self._seen.discard(process)
            except (psutil.Error, OSError):
                pass  # Unknown is not gone.
        # Also walk from processes already seen: one that has been reparented to launchd can still
        # start more commands.
        queue = [self._root, *self._seen]
        for parent in queue:
            if len(self._seen) >= LIMIT:
                break
            for pid in self._children(parent.pid):
                try:
                    child = psutil.Process(pid)
                    # Confirm the link after taking the child's identity, so a PID reused between the
                    # listing and now is not adopted.
                    if child not in self._seen and child.ppid() == parent.pid and parent.is_running():
                        self._seen.add(child)
                        queue.append(child)
                except (psutil.Error, OSError):
                    continue
                if len(self._seen) >= LIMIT:
                    break
        self._save()
        return bool(self._seen)

    def _alive(self, process) -> bool:
        return process.is_running() and process.status() != self._psutil.STATUS_ZOMBIE

    def _children(self, pid: int) -> list[int]:
        size = self._listpids(PROC_PPID_ONLY, pid, None, 0)
        if size <= 0:
            return []
        buffer = (ctypes.c_int * (size // ctypes.sizeof(ctypes.c_int) + 32))()
        # For PROC_PPID_ONLY the result is a size in bytes, not a count.
        filled = self._listpids(PROC_PPID_ONLY, pid, buffer, ctypes.sizeof(buffer))
        return [child for child in buffer[: max(0, filled) // ctypes.sizeof(ctypes.c_int)] if child > 0]

    def _save(self) -> None:
        if self._saved == self._seen:
            return
        try:
            if self._seen:
                # Not fsynced: the processes it names do not outlive a reboot either.
                commands = [[process.pid, process.create_time()] for process in self._seen]
                atomic_json(self.path, {"commands": commands}, durable=False)
            else:
                self.path.unlink(missing_ok=True)
            self._saved = set(self._seen)
        except (self._psutil.Error, OSError):
            self._saved = None  # Try again at the next sample; never fail the wrapper over this.
