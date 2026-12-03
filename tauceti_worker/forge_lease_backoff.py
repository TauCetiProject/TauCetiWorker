"""Host-wide back-off of reviews on a native forge whose review leases time out.

Before every review of a Forgejo PR the review engine takes a Git lease on the PR's repository: a
`git ls-remote` of the claim ref and a `--force-with-lease` push, under a 30 s limit. When the forge's
Git service is overloaded the lease times out, the engine exits 83 ("review source claim unavailable
before inference") and the worker moves straight on to the next candidate. Every worker on the host
does the same, so a slow forge draws more lease attempts, not fewer, and the load feeds itself
(decision 308, 3 Dec 2026: about 100 failed leases per 10 minutes per host, five for each review).

This record makes the host back off as one. After a lease timeout every worker of the host skips
that forge's review candidates until the record expires and does other work meanwhile: GitHub
reviews, repairs on either forge, or a short wait. Only reviews on that forge are held; GitHub reviews
and other forges are never affected.

The pause lasts about BASE_S (jittered by JITTER, so the host's workers do not all return at once). A
timeout from a review launched after the previous pause ended doubles it, up to CAP_S. A timeout from
a review launched before that (one already in flight when the pause began) changes nothing. A review
launched after the pause began that publishes ends the pause, and the next one starts at the base
interval again; timeouts from reviews launched before that success still change nothing. A record whose pause ended FORGET_S ago is ignored, so a later timeout starts at the base
again, and a record dated implausibly far ahead (a corrupt file or a clock step) is ignored too. The
record therefore always expires by itself.

The record lives in the host's API accounting directory (budget_dir), which every worker of the host
shares. Its failures never stop work: an unreadable or unwritable record reads as "not paused".
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import math
import random
import re
import time
from pathlib import Path

from .budget import budget_dir
from .runtime_status import atomic_json

BASE_S = 240
CAP_S = 900
JITTER = 0.25
FORGET_S = 1800

# The engine's stderr line for a lease it could not take (TauCetiReview runner/cli.py `coordinate`).
CLAIM_UNAVAILABLE = "review source claim unavailable"
# The engine exits before inference on this cause, so its log is short; read only its tail.
_TAIL_BYTES = 64 * 1024


def _path(forge: str) -> Path:
    name = re.sub(r"[^A-Za-z0-9.-]", "_", forge) or "forge"
    return budget_dir() / "forge-lease-backoff" / f"{name}.json"


@contextlib.contextmanager
def _locked(forge: str):
    path = _path(forge)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield path


def _read(path: Path, now: float) -> dict | None:
    """The record, or None when there is none, it is malformed, or it is stale."""
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    for field in ("until", "interval", "since"):
        number = value.get(field)
        if not isinstance(number, (int, float)) or isinstance(number, bool) or not math.isfinite(number):
            return None
    until, since, interval = value["until"], value["since"], value["interval"]
    if not 0 <= interval <= CAP_S or since > until or until > now + CAP_S + 60 or now - until >= FORGET_S:
        return None
    return value


def remaining(forge: str, *, now: float | None = None) -> float:
    """Seconds left in `forge`'s review pause, 0 when its reviews may run. Lock-free and read-only."""
    now = time.time() if now is None else now
    try:
        record = _read(_path(forge), now)
    except OSError:
        return 0.0
    return max(record["until"] - now, 0.0) if record else 0.0


def failed(forge: str, launched: float, *, now: float | None = None) -> float:
    """Record that a review launched at `launched` could not take its lease on `forge`. Returns the
    seconds the host now pauses that forge's reviews (0 when the record could not be written)."""
    now = time.time() if now is None else now
    try:
        with _locked(forge) as path:
            record = _read(path, now)
            if record and launched < record["until"]:
                # Launched before the current pause ended, so it says nothing the pause does not.
                return max(record["until"] - now, 0.0)
            # A cleared record (interval 0) keeps its cutoff for older failures and starts at the base.
            interval = min(record["interval"] * 2, CAP_S) if record and record["interval"] else BASE_S
            pause = min(interval * random.uniform(1 - JITTER, 1 + JITTER), CAP_S)
            atomic_json(path, {"since": now, "until": now + pause, "interval": interval}, durable=False)
            return pause
    except OSError:
        return 0.0


def succeeded(forge: str, launched: float, *, now: float | None = None) -> None:
    """A review launched at `launched` took its lease on `forge` and published. A review launched
    after the latest pause began proves leases work again, so the pause ends now and the next one
    starts at the base. The record stays, with the pause ending now, so a timeout from a review
    launched before then still changes nothing. A review that was already running when the pause
    began proves nothing about now."""
    now = time.time() if now is None else now
    try:
        with _locked(forge) as path:
            record = _read(path, now)
            if record is None:
                path.unlink(missing_ok=True)  # malformed or stale: never worth keeping
            elif launched >= record["since"] and (record["interval"] or record["until"] > now):
                atomic_json(
                    path, {"since": record["since"], "until": min(record["until"], now), "interval": 0}, durable=False
                )
    except OSError:
        pass


def claim_unavailable(log_file: Path) -> bool:
    """Whether the review engine's log says its exit 83 was a lease it could not take."""
    try:
        with open(log_file, "rb") as handle:
            handle.seek(0, 2)
            handle.seek(max(handle.tell() - _TAIL_BYTES, 0))
            return CLAIM_UNAVAILABLE.encode() in handle.read()
    except OSError:
        return False
