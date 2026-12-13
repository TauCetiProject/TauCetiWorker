"""Host-wide back-off of review and branch leases on a native forge whose leases time out.

Before every review of a Forgejo PR the review engine takes a Git lease on the PR's repository: a
`git ls-remote` of the claim ref and a `--force-with-lease` push, under TauCetiTools' time limit for
a native lease. When the forge's Git service is overloaded the lease times out, the engine exits 83 ("review source claim unavailable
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

Two further limits keep a slow forge from being met by a herd (decision 316, 3 Dec 2026: when a
pause ended, all of a 60-worker host's Forgejo-first slots leased at once, about 21 of them timed out,
and the pause went straight back to its cap):

- At most SLOTS (TAUCETI_FORGE_LEASE_SLOTS, default 4) lease attempts on the forge run at once on the
  host. A review holds its slot from the engine's launch until the engine reports the lease taken,
  refused (held by a peer) or unavailable, or exits; the review itself does not hold it. A worker that
  finds every slot busy does other work, as during a pause.
- When a pause ends, exactly one worker probes: it takes the next lease while the others keep waiting.
  Only the probe's lease ending the pause lets every worker back; a probe whose lease fails re-arms
  the pause (doubling it), and a probe that ends without a lease outcome hands the probe on.

A slot or probe whose holding process has exited, or that is older than HOLD_S, is free again, so
neither can outlive its holder.

Branch leases take part too (decision 317, 4 Dec 2026). Forgejo fix, rebase and other
branch-writing rounds each take a branch lease on the same repository (source_claims), and the
three worker hosts started about 300 fix and 40 to 80 rebase attempts per 10 minutes against a
tauceti.git whose single ref read took up to 40 s. Before trying a branch lease a worker takes a slot
here, after its pause and probe checks, and frees it as soon as the lease command returns. GitHub
leases never take a slot.

Reviews and branch leases share the slots but each kind has its own pause and its own probe
(decision 378, 13 Dec 2026). With one shared pause, about 200 review lease timeouts a day per host
on a saturated Forgejo held every fix and rebase for 76 to 85% of the day, and 983 PRs waited for a
fix round. Now a review lease timeout pauses only reviews, and a branch lease that times out or is
unavailable pauses only branch leases; a lease of either kind taken by an attempt launched after
its kind's pause began ends that pause. A branch lease timeout does not pause reviews either: a
slow forge soon times out a review lease too, which pauses reviews by itself, and the shared slots
already bound the host's concurrent lease attempts of both kinds; a probe of either kind needs a
free slot like any other attempt. The review record keeps its old file name and format, and the
review probe its `probe` key in the slots file, so a record written before this split still holds
reviews. Branch records live in a `branch/` subdirectory, and a branch probe is marked on its slot
holder entry (`"probe": "branch"`), which writers from before the split carry over untouched.

While a host runs workers from before and after the split side by side (a live update, until the
old workers' rounds end), the kinds stay partly coupled, as intended and only for that while: an old
worker's branch lease timeout or success writes the review record, so it can pause or end the new
workers' review pause, and old workers' branch work still honours review pauses and ignores branch
pauses. Every worker still shares the slots and the slot limit, except that an old worker admits a
review probe before counting the slots, so its probe can be one attempt over the limit; neither
version erases the other's probe.

The record lives in the host's API accounting directory (budget_dir), which every worker of the host
shares. Its failures never stop work: an unreadable or unwritable record reads as "not paused".
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import json
import math
import os
import random
import re
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from .budget import budget_dir
from .runtime_status import atomic_json

BASE_S = 240
CAP_S = 900
JITTER = 0.25
FORGET_S = 1800
# Concurrent lease attempts per forge per host, unless TAUCETI_FORGE_LEASE_SLOTS says otherwise.
SLOTS = 4
SLOTS_ENV = "TAUCETI_FORGE_LEASE_SLOTS"
# The longest a slot or the probe stays taken without its holder settling it: engine start, the PR
# metadata read, a lease of up to 90 s and its repository checks, with room to spare.
HOLD_S = 300
# A lease outcome whose write failed is retried for at most the shortest pause it could start.
STALE_OUTCOME_S = BASE_S * (1 - JITTER)

# The engine's stderr line for a lease it could not take (TauCetiReview runner/cli.py `coordinate`).
CLAIM_UNAVAILABLE = "review source claim unavailable"
# The engine's stderr line once it holds the lease and goes on to inference, and its line for a
# lease a peer holds (TauCetiReview runner/cli.py `main` and `coordinate`).
LEASE_TAKEN = "reviewers (after de-contention):"
LEASE_HELD_BY_PEER = "Git claim held by another reviewer"
# The engine exits before inference on this cause, so its log is short; read only its tail.
_TAIL_BYTES = 64 * 1024


# The kinds of lease attempt, each with its own pause record and probe.
REVIEW = "review"
BRANCH = "branch"


def _path(forge: str, kind: str = REVIEW) -> Path:
    """The pause record of `kind`'s leases on `forge`: `<forge>.json` for reviews (its name before
    the kinds split, beside the forge's lock and slots files), `branch/<forge>.json` for branch
    leases, so no forge's name can make it collide with another forge's files."""
    name = re.sub(r"[^A-Za-z0-9.-]", "_", forge) or "forge"
    directory = budget_dir() / "forge-lease-backoff"
    return (directory if kind == REVIEW else directory / kind) / f"{name}.json"


@contextlib.contextmanager
def _locked(forge: str, kind: str = REVIEW):
    """Hold the forge's one lock (both kinds and the slots) and yield `kind`'s record path."""
    lock_path = _path(forge).with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield _path(forge, kind)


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


def remaining(forge: str, kind: str = REVIEW, *, now: float | None = None) -> float:
    """Seconds left in the pause of `kind`'s leases on `forge`, 0 when they may run. Lock-free and
    read-only."""
    now = time.time() if now is None else now
    try:
        record = _read(_path(forge, kind), now)
    except OSError:
        return 0.0
    return max(record["until"] - now, 0.0) if record else 0.0


def _fail(path: Path, record: dict | None, launched: float, now: float) -> float:
    if record and launched < record["until"]:
        # Launched before the current pause ended, so it says nothing the pause does not.
        return max(record["until"] - now, 0.0)
    # A cleared record (interval 0) keeps its cutoff for older failures and starts at the base. A
    # failed probe (launched after the pause ended) doubles it.
    interval = min(record["interval"] * 2, CAP_S) if record and record["interval"] else BASE_S
    pause = min(interval * random.uniform(1 - JITTER, 1 + JITTER), CAP_S)
    atomic_json(path, {"since": now, "until": now + pause, "interval": interval}, durable=False)
    return pause


def _succeed(path: Path, record: dict | None, launched: float, now: float) -> None:
    if record is None:
        path.unlink(missing_ok=True)  # malformed or stale: never worth keeping
    elif launched >= record["since"] and (record["interval"] or record["until"] > now):
        atomic_json(path, {"since": record["since"], "until": min(record["until"], now), "interval": 0}, durable=False)


def failed(forge: str, launched: float, kind: str = REVIEW, *, now: float | None = None) -> float:
    """Record that a `kind` lease attempt launched at `launched` could not take its lease on `forge`.
    Returns the seconds the host now pauses that kind's leases on the forge (0 when the record could
    not be written)."""
    now = time.time() if now is None else now
    try:
        with _locked(forge, kind) as path:
            return _fail(path, _read(path, now), launched, now)
    except OSError:
        return 0.0


def succeeded(forge: str, launched: float, kind: str = REVIEW, *, now: float | None = None) -> None:
    """A review launched at `launched` took its lease on `forge`. A review launched after the latest
    pause began proves leases work again, so the pause ends now and the next one starts at the base.
    The record stays, with the pause ending now, so a timeout from a review launched before then
    still changes nothing. A review that was already running when the pause began proves nothing
    about now. Only `kind`'s pause is affected."""
    now = time.time() if now is None else now
    try:
        with _locked(forge, kind) as path:
            _succeed(path, _read(path, now), launched, now)
    except OSError:
        pass


# --- the host's lease attempts: a few slots, and one probe when a pause ends ---


def slot_limit() -> int:
    """Concurrent lease attempts (review and branch) per forge on this host: TAUCETI_FORGE_LEASE_SLOTS,
    else SLOTS."""
    try:
        value = int(os.environ.get(SLOTS_ENV, "").strip())
    except ValueError:
        return SLOTS
    return value if value >= 1 else SLOTS


def _alive(pid) -> bool:
    if type(pid) is not int or pid <= 0:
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


def _live(entry, now: float) -> bool:
    """Whether a slot or probe entry still holds: its process runs and it is younger than HOLD_S."""
    if not isinstance(entry, dict) or not isinstance(entry.get("token"), str):
        return False
    at = entry.get("at")
    if not isinstance(at, (int, float)) or isinstance(at, bool) or not math.isfinite(at):
        return False
    return now - HOLD_S < at <= now + 60 and _alive(entry.get("pid"))


def _slots_path(forge: str) -> Path:
    return _path(forge).with_suffix(".slots.json")


def _slots(forge: str, now: float) -> tuple[list[dict], dict | None]:
    """The live slot holders and the live review probe (the file's `probe`, as before the kinds
    split). All live in one file, so admission writes once. A branch probe is the holder entry
    marked as one (`_probe`)."""
    try:
        value = json.loads(_slots_path(forge).read_text())
    except (OSError, ValueError):
        return [], None
    if not isinstance(value, dict):
        return [], None
    holders = value.get("holders")
    holders = [entry for entry in holders if _live(entry, now)] if isinstance(holders, list) else []
    probe = value.get("probe")
    return holders, probe if _live(probe, now) else None


def _probe(kind: str, holders: list[dict], review_probe: dict | None) -> dict | None:
    """`kind`'s live probe: the review probe, or the live holder marked as the branch probe."""
    if kind == REVIEW:
        return review_probe
    return next((entry for entry in holders if entry.get("probe") == kind), None)


def _write_slots(forge: str, holders: list[dict], review_probe: dict | None) -> None:
    value: dict = {"holders": holders}
    if review_probe:
        value["probe"] = review_probe
    atomic_json(_slots_path(forge), value, durable=False)


def _holders(forge: str, now: float) -> list[dict]:
    return _slots(forge, now)[0]


def _pending(record: dict | None, now: float) -> bool:
    """A pause that has run out but that no lease has ended yet: the next attempt is the probe."""
    return bool(record) and record["interval"] > 0 and record["until"] <= now


def _refusal(forge: str, kind: str, record: dict | None, holders: list[dict], probe: dict | None, now: float) -> str:
    if record and record["until"] > now:
        return f"{forge} {kind} leases backing off host-wide, {record['until'] - now:.0f}s left"
    if _pending(record, now) and probe:
        return f"{forge} {kind} leases backing off host-wide; a peer is probing the forge"
    # Every attempt, a probe included, needs a free slot: the other kind may hold them all.
    limit = slot_limit()
    if len(holders) >= limit:
        return f"{forge} leases: {len(holders)} attempts in flight on this host (limit {limit})"
    return ""


def blocked(forge: str, kind: str = REVIEW, *, now: float | None = None) -> str:
    """Why `admit` would refuse a `kind` lease attempt on `forge` now, or "" when it might admit it.
    Lock-free and read-only, so candidate selection can skip held work before any request to the
    forge."""
    now = time.time() if now is None else now
    try:
        holders, review_probe = _slots(forge, now)
        record = _read(_path(forge, kind), now)
        return _refusal(forge, kind, record, holders, _probe(kind, holders, review_probe), now)
    except OSError:
        return ""


@dataclass
class Ticket:
    """One admitted lease attempt. `settle` it once its outcome is known; settling again is harmless."""

    forge: str
    token: str
    launched: float
    probe: bool
    kind: str = REVIEW
    _settled: bool = False
    _recorded: bool = False  # the outcome's pause update is written
    _freed: bool = False  # the slot (and any probe) is freed
    _outcome: str | None = None  # the first outcome given, which every retry records
    _observed: float = 0.0  # when that outcome was seen
    _guard: threading.Lock = dataclasses.field(default_factory=threading.Lock, repr=False)

    @property
    def settled(self) -> bool:
        """Whether the outcome is recorded and the slot (and any probe) freed."""
        return self._settled

    def settle(self, outcome: str, *, now: float | None = None) -> float:
        """`outcome` is "leased", "failed" (the lease was unavailable) or "none" (no lease outcome:
        a peer held it, the engine stopped first, or the outcome is unknown). Records the outcome,
        then frees the slot and, for a probe, hands the probe on. Returns the pause a failure set.

        The two writes are tracked apart: a pause update that fails still frees the slot, so a
        finished attempt never keeps it, and a later call (the watcher's exit, the round's cleanup)
        retries whichever write failed. The ticket counts as settled once both succeeded; the
        outcome's own write is idempotent. A retry records the first outcome as of when it was seen,
        and drops it once it is older than the shortest pause (STALE_OUTCOME_S): by then a pause it
        would have started is over, and later leases know more about the forge than it does."""
        now = time.time() if now is None else now
        with self._guard:
            if self._settled:
                return 0.0
            if self._outcome is None:
                self._outcome, self._observed = outcome, now
            outcome, seen = self._outcome, self._observed
            pause = 0.0
            try:
                with _locked(self.forge, self.kind) as path:
                    if not self._recorded and now - seen >= STALE_OUTCOME_S:
                        self._recorded = True  # too old to record; see above
                    if not self._recorded:
                        try:
                            record = _read(path, seen)
                            if outcome == "leased":
                                _succeed(path, record, self.launched, seen)
                            elif outcome == "failed":
                                pause = max(_fail(path, record, self.launched, seen) - (now - seen), 0.0)
                            self._recorded = True
                        except OSError:
                            pass
                    if not self._freed:
                        holders, review_probe = _slots(self.forge, now)
                        _write_slots(
                            self.forge,
                            [entry for entry in holders if entry["token"] != self.token],
                            review_probe if review_probe and review_probe["token"] != self.token else None,
                        )
                        self._freed = True
            except OSError:
                return pause
            self._settled = self._recorded and self._freed
            return pause


def admit(forge: str, kind: str = REVIEW, *, now: float | None = None) -> tuple[Ticket | None, str]:
    """May this process start a `kind` lease attempt on `forge` now? Returns (ticket, "") when
    admitted, with ticket.probe set when this attempt probes the forge after its kind's pause;
    (None, why) when refused; and (None, "") when the records cannot be used, which never stops
    work."""
    now = time.time() if now is None else now
    try:
        with _locked(forge, kind) as path:
            record = _read(path, now)
            holders, review_probe = _slots(forge, now)
            why = _refusal(forge, kind, record, holders, _probe(kind, holders, review_probe), now)
            if why:
                return None, why
            entry = {"token": uuid.uuid4().hex, "pid": os.getpid(), "at": now}
            probing = _pending(record, now)
            if probing and kind == REVIEW:
                review_probe = entry
            elif probing:
                # Marked on the holder entry, which writers from before the split keep as it is.
                entry["probe"] = kind
            _write_slots(forge, [*holders, entry], review_probe)
            return Ticket(forge, entry["token"], now, probing, kind), ""
    except OSError:
        return None, ""


def lease_outcome(text: str) -> str | None:
    """The lease outcome the engine's output shows, or None while it shows none."""
    if CLAIM_UNAVAILABLE in text:
        return "failed"
    if LEASE_TAKEN in text:
        return "leased"
    if LEASE_HELD_BY_PEER in text:
        return "none"
    return None


@contextlib.contextmanager
def watching(ticket: Ticket | None, log_file: Path, *, poll_s: float = 0.25):
    """Settle `ticket` as soon as the engine writing `log_file` reports its lease outcome, so the
    slot is freed (and a probe's pause ended or re-armed) while the review itself goes on. On leaving,
    a ticket the output never settled is settled from the whole output, else as "none"."""
    if ticket is None:
        yield
        return
    try:
        start = log_file.stat().st_size
    except OSError:
        start = 0
    stop = threading.Event()

    def scan() -> str | None:
        try:
            with open(log_file, "rb") as handle:
                handle.seek(start)
                return lease_outcome(handle.read().decode(errors="replace"))
        except OSError:
            return None

    def watch():
        offset, carry = start, b""
        while not stop.wait(poll_s):
            try:
                with open(log_file, "rb") as handle:
                    handle.seek(offset)
                    chunk = handle.read()
            except OSError:
                continue
            offset += len(chunk)
            text = carry + chunk
            outcome = lease_outcome(text.decode(errors="replace"))
            if outcome:
                ticket.settle(outcome)
                return
            carry = text[-256:]

    thread = threading.Thread(target=watch, name="forge-lease-watch", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=5)
        ticket.settle(scan() or "none")


def claim_unavailable(log_file: Path) -> bool:
    """Whether the review engine's log says its exit 83 was a lease it could not take."""
    try:
        with open(log_file, "rb") as handle:
            handle.seek(0, 2)
            handle.seek(max(handle.tell() - _TAIL_BYTES, 0))
            return CLAIM_UNAVAILABLE.encode() in handle.read()
    except OSError:
        return False
