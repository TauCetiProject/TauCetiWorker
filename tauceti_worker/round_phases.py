"""Seconds a round spends in each phase, measured across all of the round's processes.

`activity.Round` names a journal file in `TAUCETI_ROUND_PHASES`. Any process of the round that
inherits the variable (the worker, its agent session, the `gh` and Forgejo wrappers it runs,
`tauceti-verify`) appends one short JSON line per measured interval. Lines are written with a
single O_APPEND write, well under PIPE_BUF, so concurrent writers need no lock. The round reads and
removes the journal when it finishes and emits one activity receipt, so only the activity preparer
ever writes the shared SQLite database.

Phases may nest: verify and Forgejo calls usually run inside an agent session, so phases are not
additive. Recording never raises; a lost line only makes a total smaller.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from pathlib import Path

ENV = "TAUCETI_ROUND_PHASES"
PHASES = ("cache_preparation", "agent", "review", "verify", "forgejo", "github")


def record(phase: str, seconds: float, path: str | os.PathLike | None = None) -> None:
    path = path or os.environ.get(ENV)
    if not path or phase not in PHASES:
        return
    try:
        line = json.dumps({"phase": phase, "seconds": round(max(0.0, float(seconds)), 3)}) + "\n"
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)
    except (OSError, TypeError, ValueError):
        pass


@contextlib.contextmanager
def timed(phase: str):
    started = time.monotonic()
    try:
        yield
    finally:
        record(phase, time.monotonic() - started)


def collect(path: Path) -> dict:
    """Totals and interval counts per phase from a round's journal, which is then removed."""
    seconds: dict[str, float] = {}
    counts: dict[str, int] = {}
    try:
        text = path.read_text(errors="replace")
    except OSError:
        text = ""
    for line in text.splitlines():
        try:
            value = json.loads(line)
            phase, amount = value["phase"], float(value["seconds"])
        except (ValueError, KeyError, TypeError):
            continue
        if phase in PHASES and amount >= 0:
            seconds[phase] = round(seconds.get(phase, 0.0) + amount, 3)
            counts[phase] = counts.get(phase, 0) + 1
    with contextlib.suppress(OSError):
        path.unlink()
    return dict(seconds=seconds, counts=counts)
