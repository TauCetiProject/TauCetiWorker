"""Out-of-band observer for `scripts/tauceti-lean` pressure waits during agent rounds.

`scripts/tauceti-lean` cannot write wait notices to stdout/stderr by default because `lake build
--iofail` treats any output from a successful compiler invocation as a build failure. Instead, when
``TAUCETI_LEAN_PRESSURE_WAIT_LOG`` is set in the agent environment, waiting compilers append compact
JSONL records there after a grace period, and this monitor coalesces concurrent waiters into
rate-limited lines in the worker log.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

from .config import log

WAIT_LOG_VARIABLE = "TAUCETI_LEAN_PRESSURE_WAIT_LOG"
DEFAULT_POLL_INTERVAL_SECONDS = 2.0
DEFAULT_REPORT_INTERVAL_SECONDS = 60.0
DEFAULT_STALE_AFTER_SECONDS = 150.0


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def format_wait_message(active: dict[int, dict]) -> str:
    """Format a single coalesced status line for one or more waiting Lean compilers."""
    count = len(active)
    latest = max(active.values(), key=lambda entry: entry.get("_seen_at", 0.0))
    reason = str(latest.get("reason") or "capacity")
    reason_label = {"ram": "RAM", "cpu": "CPU", "cpu+ram": "CPU+RAM"}.get(reason, reason)

    details: list[str] = []
    if reason in {"cpu", "cpu+ram"} and latest.get("cpu") is not None and latest.get("cpu_limit") is not None:
        details.append(f"CPU {float(latest['cpu']):.1f}% / {latest['cpu_limit']}%")
    if reason in {"ram", "cpu+ram"}:
        if latest.get("mem_used") is not None and latest.get("mem_limit") is not None:
            details.append(f"memory {float(latest['mem_used']):.1f}% / {latest['mem_limit']}% used")
        avail = latest.get("mem_available_bytes")
        total = latest.get("mem_total_bytes")
        if isinstance(avail, int | float) and isinstance(total, int | float) and total > 0:
            details.append(f"{avail / 1024**3:.1f} / {total / 1024**3:.1f} GiB available")
        headroom = latest.get("headroom_bytes")
        if isinstance(headroom, int | float):
            details.append(f"cgroup headroom {headroom / 1024**3:.1f} GiB")

    targets = sorted({str(entry["target"]) for entry in active.values() if entry.get("target")})
    if targets:
        sample = targets[0] if len(targets) == 1 else f"{targets[0]} (+{len(targets) - 1} more)"
        details.append(f"e.g. {sample}")

    suffix = f" ({', '.join(details)})" if details else ""
    return f"lean-pressure: {count} Lean compiler(s) waiting for {reason_label}{suffix}"


class LeanPressureMonitor:
    """Tail an ephemeral JSONL wait log and emit coalesced, rate-limited worker log notices."""

    def __init__(
        self,
        path: Path,
        *,
        owned: bool,
        emit: Callable[[str], None] = log,
        poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
        report_interval: float = DEFAULT_REPORT_INTERVAL_SECONDS,
        stale_after: float = DEFAULT_STALE_AFTER_SECONDS,
        pid_alive: Callable[[int], bool] = _pid_alive,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.path = path
        self._owned = owned
        self._emit = emit
        self._poll_interval = poll_interval
        self._report_interval = report_interval
        self._stale_after = stale_after
        self._pid_alive = pid_alive
        self._clock = clock
        self._offset = 0
        self._active: dict[int, dict] = {}
        self._announced_wait = False
        self._last_emitted_at: float | None = None
        self._thread: threading.Thread | None = None

    @classmethod
    def start(
        cls,
        env: dict[str, str],
        *,
        emit: Callable[[str], None] = log,
        poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
        report_interval: float = DEFAULT_REPORT_INTERVAL_SECONDS,
        stale_after: float = DEFAULT_STALE_AFTER_SECONDS,
    ) -> tuple[dict[str, str], LeanPressureMonitor | None]:
        """Prepare an agent environment with an out-of-band wait log on Linux.

        Returns ``(env_for_child, monitor)``. Never mutates ``env`` and never raises on filesystem
        errors: observability must not prevent an agent from launching.
        """
        if sys.platform != "linux":
            return env, None
        existing = env.get(WAIT_LOG_VARIABLE)
        if existing:
            return env, cls(
                Path(existing),
                owned=False,
                emit=emit,
                poll_interval=poll_interval,
                report_interval=report_interval,
                stale_after=stale_after,
            )
        try:
            fd, raw_path = tempfile.mkstemp(prefix="tauceti-lean-pressure-", suffix=".jsonl")
            os.close(fd)
        except OSError:
            return env, None
        child_env = dict(env)
        child_env[WAIT_LOG_VARIABLE] = raw_path
        return child_env, cls(
            Path(raw_path),
            owned=True,
            emit=emit,
            poll_interval=poll_interval,
            report_interval=report_interval,
            stale_after=stale_after,
        )

    def poll_once(self) -> None:
        """Consume newly appended events and emit a coalesced status line when due."""
        now = self._clock()
        try:
            with self.path.open("r", encoding="utf-8", errors="replace") as stream:
                stream.seek(self._offset)
                lines = stream.readlines()
                self._offset = stream.tell()
        except OSError:
            lines = []

        for raw in lines:
            raw = raw.strip()
            if not raw:
                continue
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            pid = event.get("pid")
            if type(pid) is not int:
                continue
            kind = event.get("event")
            if kind == "waiting":
                record = dict(event)
                record["_seen_at"] = now
                self._active[pid] = record
            elif kind == "resumed":
                self._active.pop(pid, None)

        # Drop compilers that exited without sending a resumed event (e.g. killed build).
        for pid in list(self._active):
            age = now - self._active[pid].get("_seen_at", now)
            if age > self._stale_after or not self._pid_alive(pid):
                self._active.pop(pid, None)

        if self._active:
            if not self._announced_wait or (
                self._last_emitted_at is not None and now - self._last_emitted_at >= self._report_interval
            ):
                self._emit(format_wait_message(self._active))
                self._announced_wait = True
                self._last_emitted_at = now
        elif self._announced_wait:
            self._emit("lean-pressure: capacity available; Lean compilation resumed")
            self._announced_wait = False
            self._last_emitted_at = None

    def watch(self, finished: threading.Event) -> None:
        """Poll in the background until ``finished`` is set."""

        def _loop() -> None:
            while not finished.wait(self._poll_interval):
                with contextlib.suppress(Exception):
                    self.poll_once()

        self._thread = threading.Thread(target=_loop, name="lean-pressure-monitor", daemon=True)
        self._thread.start()

    def close(self) -> None:
        if self._thread is not None:
            self._thread.join(3)
            self._thread = None
        if self._owned:
            with contextlib.suppress(OSError):
                self.path.unlink(missing_ok=True)
