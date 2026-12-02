"""How long claimed work waits for an unreachable claim namespace before running unclaimed.

A claim that cannot be read or written (GitHub unreachable from this host, a claims repository this
account can no longer push to) defers the work it guards, so a short blip never runs one paid task
twice. The wait is bounded: once the namespace has been unreachable for `wait_bound()` seconds the
work proceeds unclaimed, with a warning in the log and an activity receipt. Duplicate paid work is
the lesser risk; a long outage or a revoked permission must not stop the fleet (decision 254).

The first failure is recorded in the worker's state directory, so the bound survives the round's
exit and every retry that follows. The outage belongs to the namespace, not to one work item: its
first failure dates it, whichever item failed, so a worker that moves on to other candidates
during an outage is not given a fresh wait for each (the record lists the failed keys only for
diagnosis). Only a successful acquire ends the outage and clears the record; a collision proves
the namespace readable, not writable. A record with no failure for `FORGET_S` describes an earlier
outage and is ignored, so a later blip waits again.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from .config import log, warn_red
from .constants import CLAIM_UNAVAILABLE_RETRY_S

STATE_FILE = "claim-outage.json"
DEFAULT_WAIT_S = 600
FORGET_S = 1800


def wait_bound() -> float:
    """Seconds to defer before proceeding unclaimed: $TAUCETI_CLAIM_UNREACHABLE_WAIT_S, else 600.
    Zero proceeds unclaimed at once, the behaviour before claim errors deferred."""
    raw = os.environ.get("TAUCETI_CLAIM_UNREACHABLE_WAIT_S", "").strip()
    try:
        value = float(raw) if raw else DEFAULT_WAIT_S
    except ValueError:
        return DEFAULT_WAIT_S
    return value if value >= 0 else DEFAULT_WAIT_S


def _read(path: Path, now: float) -> dict | None:
    """The current outage, or None when there is none (no record, or no failure for FORGET_S)."""
    try:
        value = json.loads(path.read_text())
        first, last = float(value["first"]), float(value["last"])
        keys = [str(key) for key in value.get("keys", [])]
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
    if not first <= last <= now + 60 or now - last >= FORGET_S:
        return None
    return {"first": first, "last": last, "keys": keys}


def failed(state: Path, key: str, *, now: float | None = None) -> tuple[bool, float, float]:
    """Record that `key`'s claim could not be taken. Returns (proceed unclaimed, seconds the
    namespace has been unreachable, seconds left to wait)."""
    from .runtime_status import atomic_json

    now = time.time() if now is None else now
    path = Path(state) / STATE_FILE
    outage = _read(path, now) or {"first": now, "last": now, "keys": []}
    outage["last"] = now
    if key not in outage["keys"]:
        outage["keys"] = (outage["keys"] + [key])[-50:]  # for diagnosis only; the outage is the namespace's
    try:
        atomic_json(path, outage)
    except OSError as error:
        # Without a durable record the wait could never end: run the work unclaimed instead.
        log(f"claims: cannot record the claim outage ({error}); not waiting for the claim namespace")
        return True, 0.0, 0.0
    age = now - outage["first"]
    remaining = wait_bound() - age
    return remaining <= 0, age, max(remaining, 0.0)


def reached(state: Path) -> None:
    """A claim was taken: the namespace is writable again, so any recorded outage is over. Only a
    successful acquire may call this. A collision proves the namespace readable, not writable, and
    a revoked push permission would otherwise restart the wait at every peer-held candidate."""
    try:
        (Path(state) / STATE_FILE).unlink(missing_ok=True)
    except OSError:
        pass


def defer_or_proceed(state: Path, key: str, what: str, claim_repo: str) -> float | None:
    """For a claim of `key` that failed with an error: None to proceed unclaimed (after logging the
    warning and recording it on the round), else the time to retry at."""
    proceed, outage, remaining = failed(state, key)
    if not proceed:
        log(
            f"{what}: claim namespace {claim_repo} unavailable; deferring "
            f"({outage:.0f}s so far, proceeding unclaimed after {wait_bound():.0f}s)"
        )
        return time.time() + min(CLAIM_UNAVAILABLE_RETRY_S, max(remaining, 1.0))
    warn_red(
        f"{what}: claim namespace {claim_repo} unreachable for {outage:.0f}s; proceeding UNCLAIMED "
        f"(a duplicate is possible). If this persists, this account cannot push there; set "
        f"CLAIM_REPO=<a repo your whole fleet can push to>."
    )
    try:
        from . import activity

        activity.emit(
            "claim_unclaimed",
            round_id=os.environ.get("TAUCETI_ACTIVITY_ROUND_ID"),
            claim_key=key,
            claim_repo=claim_repo,
            outage_seconds=round(outage),
        )
    except Exception:
        pass  # Reporting must not prevent useful work.
    return None
