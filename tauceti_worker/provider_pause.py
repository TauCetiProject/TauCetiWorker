"""Host-wide pause of reviews on a provider that refused them for lack of credit.

When the Anthropic API answers "Credit balance is too low" (HTTP 400, `billing_error`), every review
on every worker of the host would be refused the same way until somebody refills the account. A
per-worker back-off still lets each of the host's workers start its own review, and its rubrics,
every interval (about 27 reviews per 30 minutes on a 60-worker host in the November 2026 outage).
This record makes the host pause those reviews as one: workers skip review candidates that need the
refused provider and keep doing any other work, and one worker at a time probes when the pause ends.

The interval starts at BASE_S and doubles with each refused probe, up to CAP_S. A probe the provider
serves clears the record, so reviews resume on every worker with no manual step. A worker holds the
probe for at most PROBE_LEASE_S; a probe that never reached the provider (a head that moved, a
claim held by a peer) hands it back at once so another worker can probe. Only a call admitted after
the latest refusal and served by the provider lifts the pause, so a review that was already running
when the outage began cannot end it.

The record lives in the host's API accounting directory (budget_dir), which every worker of the host
shares. Its failures never stop work: an unreadable record reads as "not paused".
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import time
from pathlib import Path

from .budget import budget_dir
from .runtime_status import atomic_json

BASE_S = 300
CAP_S = 3600
PROBE_LEASE_S = 1800

# The provider this module pauses: the Claude CLI billed to the host's Anthropic API key.
CLAUDE_API = "claude-api"


def _path(provider: str) -> Path:
    return budget_dir() / "provider-pause" / f"{provider}.json"


@contextlib.contextmanager
def _locked(provider: str):
    path = _path(provider)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield path


def _read(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    for field in ("until", "interval"):
        if not isinstance(value.get(field), (int, float)):
            return None
    return value


def state(provider: str = CLAUDE_API) -> dict | None:
    """The current record, or None when the provider is not paused."""
    try:
        return _read(_path(provider))
    except OSError:
        return None


def blocked(worker: str, provider: str = CLAUDE_API, *, now: float | None = None) -> str:
    """Why `admit` would refuse `worker` now, or "" when it might admit it. Read-only, and lock-free:
    a stale answer only moves the decision to `admit`, which is still asked before any review.

    It reads the record even when the lock cannot be taken, where `admit` fails open: a pause it
    can see is still honoured, which only skips a review that the provider would refuse anyway.

    Lets candidate selection skip a paused review before its claim read. Each such read is a Git
    request to GitHub, and on 29 Nov a 60-worker host idling through paused reviews made about 14
    of them a second, until GitHub restricted the host's address."""
    now = time.time() if now is None else now
    record = state(provider)
    if record is None:
        return ""
    holder, lease = record.get("probe_holder"), record.get("probe_until") or 0
    if holder == worker and lease > now:
        return ""
    if now < record["until"]:
        left = int(record["until"] - now)
        return (
            f"{provider} reviews paused host-wide: provider credit balance exhausted; "
            f"next probe in {left // 60}m {left % 60:02d}s"
        )
    if holder and lease > now:
        return f"{provider} reviews paused host-wide: {holder} is probing the provider"
    return ""


def admit(worker: str, provider: str = CLAUDE_API, *, now: float | None = None) -> tuple[bool, str]:
    """May `worker` start a review on `provider` now? Returns (allowed, why).

    `why` is "" with no pause, "probe" when this call made `worker` the probe, and otherwise the
    reason to log. The probe holder stays admitted for the rest of its lease, so a probe whose first
    candidate is declined can try the next one in the same round."""
    now = time.time() if now is None else now
    try:
        with _locked(provider) as path:
            record = _read(path)
            if record is None:
                return True, ""
            holder, lease = record.get("probe_holder"), record.get("probe_until") or 0
            if holder == worker and lease > now:
                return True, "probe"
            if now < record["until"]:
                left = int(record["until"] - now)
                return False, (
                    f"{provider} reviews paused host-wide: provider credit balance exhausted; "
                    f"next probe in {left // 60}m {left % 60:02d}s"
                )
            if holder and lease > now:
                return False, f"{provider} reviews paused host-wide: {holder} is probing the provider"
            record.update(probe_holder=worker, probe_until=now + PROBE_LEASE_S)
            atomic_json(path, record)
            return True, "probe"
    except OSError:
        return True, ""


def refused(worker: str, provider: str = CLAUDE_API, *, now: float | None = None) -> dict | None:
    """The provider refused `worker`'s review for lack of credit: start or lengthen the pause.

    A refusal from the probe, or after the pause has ended, doubles the interval. A refusal from a
    review that was already running when the pause began leaves the interval alone, so the reviews a
    host had in flight at the start of an outage do not escalate it to the cap at once."""
    now = time.time() if now is None else now
    try:
        with _locked(provider) as path:
            record = _read(path)
            holder, lease = (record or {}).get("probe_holder"), (record or {}).get("probe_until") or 0
            other_probe = bool(holder) and holder != worker and lease > now
            if record is None:
                record = {"provider": provider, "since": now, "interval": BASE_S, "refusals": 0}
                record["until"] = now + BASE_S
            elif holder == worker or (now >= record["until"] and not other_probe):
                record["interval"] = min(CAP_S, max(BASE_S, int(record["interval"]) * 2))
                record["until"] = now + record["interval"]
            record["refusals"] = int(record.get("refusals") or 0) + 1
            record["last_refusal"] = now
            record["last_worker"] = worker
            if not other_probe:
                # Another worker's live probe keeps its lease; only its own outcome settles it.
                record.pop("probe_holder", None)
                record.pop("probe_until", None)
            atomic_json(path, record)
            return record
    except OSError:
        return None


def served(worker: str, admitted_at: float, provider: str = CLAUDE_API) -> dict | None:
    """The provider served a call admitted at `admitted_at`: end the pause for every worker, unless
    the call began before the latest refusal (it proves nothing about the account now). Returns
    the cleared record, or None."""
    try:
        with _locked(provider) as path:
            record = _read(path)
            if record is None:
                return None
            last = record.get("last_refusal")
            if isinstance(last, (int, float)) and admitted_at <= last:
                if record.get("probe_holder") == worker:
                    record.pop("probe_holder", None)
                    record.pop("probe_until", None)
                    atomic_json(path, record)
                return None
            path.unlink(missing_ok=True)
            return record
    except OSError:
        return None


def release(worker: str, provider: str = CLAUDE_API) -> None:
    """`worker`'s probe ended without reaching the provider: let the next worker probe at once."""
    try:
        with _locked(provider) as path:
            record = _read(path)
            if record is not None and record.get("probe_holder") == worker:
                record.pop("probe_holder", None)
                record.pop("probe_until", None)
                atomic_json(path, record)
    except OSError:
        return


def applies(reviewers: str) -> bool:
    """Whether a review with these reviewers needs only the paused Claude API provider."""
    names = {r.strip() for r in (reviewers or "").split(",") if r.strip()}
    api = os.environ.get("TAUCETI_CLAUDE_BILLING") == "api"
    return api and bool(names) and all(name == "claude" or name.startswith("claude-") for name in names)
