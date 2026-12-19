"""The automatic Mathlib bump: land the open bump PR through the emergency lane at a quiet hour.

TauCeti's `update.yml` keeps one bump PR open (`bump-mathlib/<target>`, authored by the review App)
while Fleet `bump` rounds repair it, but the PR practically never goes green on its own against a
`main` that lands a batch every hour or two. Bumps have landed only when a repository admin labelled
the PR `large-refactor` and commented `gerat r+` and `gerat emergency`, so the queue staged it as a
head batch of its own and its repair fixed the breakage in place (decisions 290, 348, 351, 357).
This pass does the same without a person, under these rules (docs/queue/operations.md, "Automatic
Mathlib bumps"):

* **Off by default.** Nothing happens until an admin sets `bump_auto_emergency` (and the emergency
  lane itself, `emergency_enabled`, is on). Turning it off stops new attempts; one in flight keeps its
  time cap.
* **When.** All of: the current UTC hour is in [`bump_auto_window_start_hour`,
  `bump_auto_window_end_hour`) (default 14 to 18 UTC, 01:00 to 05:00 AEDT); the previous automatic
  attempt ended at least `bump_auto_min_gap_seconds` ago (default 40 hours); `bump_auto_blocked` is
  off; no emergency batch or request exists; and the queue is not stalled (no inference hold, no
  head-progress alert, no stalled repair of the head, no stalled-head ejection under way).
* **What.** Exactly one open PR authored by the review App (`Bot` account type) with its head on a
  `bump-mathlib/` branch of the served repository, targeting the canonical branch, not a draft,
  mergeable, without a hold or no-repair label and not already in the queue. Its own changes (merge
  base to head) must touch `lake-manifest.json`, nothing outside `TauCeti/` but the two Lake pins,
  and `lean-toolchain` only when `bump_auto_toolchain` allows a toolchain bump.
* **How.** The controller approves the exact head with evidence of kind `bump_auto` (admission keeps
  that approval only while this pass's record names the input and head, and the paths and the live
  Mathlib-bump check still pass: `AdmissionIntake._bump_auto_approval`), then requests the emergency
  lane as actor `controller:bump-auto`. Staging, its audits and repair are unchanged.
* **Time cap.** An attempt not landed `bump_auto_max_seconds` (default 4 hours) after it started is
  withdrawn as `gerat emergency-` and then `gerat r-` would withdraw it (`cancel_emergency`, then
  `_withdraw` with `remove_member`), unless its batch is already landing. The batch ref and repair
  submissions stay retained, and the comment and escalation name them.
* **One at a time, no repeats.** The record (`state:bump_auto`) allows one attempt in flight. An
  attempt that ends without landing, for any reason but a conflict with `main` found before its batch
  held the head, sets `bump_auto_blocked` (in the same transaction); nothing starts again until an
  admin clears it (`tauceti-queue settings set bump_auto_blocked false`). An automatic approval is
  never drawn into an ordinary batch (`Controller._waiting`).
* **Audit trail.** Every action posts a `:robot:` comment on the bump PR saying what and why, is
  journaled (`bump-auto-*`), is shown under `status.bump_auto`, and is sent to the operator; a
  blocking end is also a status alert.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from . import chain, diff_guard, repair_stall
from .bump_push import BUMP_AUTHORS, BUMP_PREFIX
from .eligibility import KEEP

ACTOR = "controller:bump-auto"
EVIDENCE_KIND = "bump_auto"
REVIEWER = "automatic Mathlib bump (queue)"
APP_SLUG = "tauceti-review-bot"
LIBRARY = "TauCeti/"
MANIFEST = "lake-manifest.json"
TOOLCHAIN = "lean-toolchain"
# Labels a person puts on the bump PR to keep it out of automatic landing, besides `no_repair_labels`.
HOLD_LABELS = KEEP | {"on-hold"}
# The bump PR is searched for at most this often while every other condition holds.
CHECK_SECONDS = 300
# Controller state keys (under `state:`).
ACTIVE = "bump_auto"
LAST = "bump_auto_last"
SKIP = "bump_auto_skip"
CHECKED = "bump_auto_checked_at"

LIVE = ("waiting", "reserved", "inserted")


# --- conditions ----------------------------------------------------------------------------------


def window_open(start: int, end: int, hour: int) -> bool:
    """Whether UTC `hour` lies in [start, end), which may wrap past midnight; empty when start == end."""
    if not (0 <= start < 24 and 0 <= end < 24) or start == end:
        return False
    return start <= hour < end if start < end else hour >= start or hour < end


def stalled(ctl) -> str | None:
    """Why the queue counts as stalled for this pass, or None."""
    hold = ctl._state("inference_hold")
    if hold:
        return f"inference hold since {repair_stall.clock(hold['since'])}"
    if ctl._state("stalled_head_eject"):
        return "a stalled head is being ejected"
    head = ctl._head()
    progress = ctl._state("head_progress")
    if head is not None and progress and progress.get("alerted_at"):
        return f"head batch {head['id']} has made no progress since {repair_stall.clock(progress['since'])}"
    if head is not None and any(s.get("batch_id") == head["id"] for s in ctl._repair_stalls().values()):
        return f"the repair of head batch {head['id']} is stalled"
    return None


def blocker(ctl, now: float) -> str | None:
    """Why no automatic bump may start now, from local state only; None when one may."""
    if not ctl.setting("bump_auto_emergency"):
        return "off (`bump_auto_emergency`)"
    if ctl.setting("bump_auto_blocked"):
        return "paused after an attempt that did not land (`bump_auto_blocked`)"
    if not ctl.setting("emergency_enabled"):
        return "the emergency lane is off (`emergency_enabled`)"
    if not ctl.setting("publication_enabled"):
        return "publication is off"
    if not policy_admission(ctl):
        return "policy admission is not running"
    if int(ctl.setting("bump_auto_max_seconds")) <= 0:
        return "no time cap is set (`bump_auto_max_seconds` is 0)"
    start, end = int(ctl.setting("bump_auto_window_start_hour")), int(ctl.setting("bump_auto_window_end_hour"))
    if not window_open(start, end, time.gmtime(now).tm_hour):
        return f"outside the window {start:02d}:00 to {end:02d}:00 UTC"
    last = ctl._state(LAST)
    gap = int(ctl.setting("bump_auto_min_gap_seconds"))
    if last and now - last["ended_at"] < gap:
        return f"the previous automatic bump ended {repair_stall.clock(last['ended_at'])}; next from {repair_stall.clock(last['ended_at'] + gap)}"
    if ctl._emergency_batch() is not None or ctl._flagged_inputs():
        return "another emergency is active"
    return stalled(ctl)


def policy_admission(ctl) -> bool:
    """Only policy admission checks the automatic approval (`AdmissionPoller._bump_auto_approval`); the
    legacy approval poller would keep it unchecked."""
    return ctl.admission is not None


def hold_labels(ctl) -> set[str]:
    return HOLD_LABELS | {str(label).lower() for label in ctl.setting("no_repair_labels") or ()}


def unsuitable(ctl, pull) -> str | None:
    """Why this bump PR may not be landed automatically, from what the search read; None when it may."""
    if not pull.author_bot or pull.author_login not in BUMP_AUTHORS:
        return f"#{pull.number} is not authored by the bump App"
    if pull.head_repo != ctl.repository or not pull.head_ref.startswith(BUMP_PREFIX):
        return f"#{pull.number}'s head is not a {BUMP_PREFIX} branch of {ctl.repository}"
    if pull.base_ref != ctl.canonical_branch:
        return f"#{pull.number} does not target {ctl.canonical_branch}"
    if pull.draft:
        return f"#{pull.number} is a draft"
    held = {label.lower() for label in pull.labels} & hold_labels(ctl)
    if held:
        return f"#{pull.number} carries {', '.join(sorted(held))}"
    if pull.mergeable != "MERGEABLE":
        what = "conflicts with" if pull.mergeable == "CONFLICTING" else "has no mergeability against"
        return f"#{pull.number} {what} {ctl.canonical_branch}"
    return None


def path_problem(paths, *, toolchain: bool, library: str = LIBRARY) -> str | None:
    """Why a bump's own changed paths are not an automatic bump's; None when they are. A Mathlib-only
    bump changes `lake-manifest.json` and library files; `toolchain` also allows `lean-toolchain`."""
    paths = set(paths)
    if MANIFEST not in paths:
        return f"it does not change {MANIFEST}"
    outside = sorted(p for p in paths if not p.startswith(library) and p not in (MANIFEST, TOOLCHAIN))
    if outside:
        return f"it changes {', '.join(outside[:5])} outside {library} and the Lake pins"
    if TOOLCHAIN in paths and not toolchain:
        return f"it moves {TOOLCHAIN}, and toolchain bumps are not automatic (`bump_auto_toolchain`)"
    return None


def changed(ctl, live) -> str | None:
    """Why the final read of the bump PR (`fetch_pr`) no longer qualifies it; None when it still does.
    The search result may be minutes old: a hold label, a draft or a retarget since then stops the start."""
    if live.state != "open":
        return f"#{live.number} closed while it was checked"
    if live.draft:
        return f"#{live.number} is a draft"
    if live.base_ref != ctl.canonical_branch:
        return f"#{live.number} does not target {ctl.canonical_branch}"
    if live.author_login not in BUMP_AUTHORS:
        return f"#{live.number} is not authored by the bump App"
    held = {label.lower() for label in live.labels} & hold_labels(ctl)
    if held:
        return f"#{live.number} carries {', '.join(sorted(held))}"
    return None


def pins_moved(clone: str, canonical: str, head: str) -> bool:
    """Whether the head's `lake-manifest.json` differs from the canonical branch's: a PR whose pins
    `main` already has would land only its library changes."""
    out = chain.git(clone, "diff", "--name-only", "-z", canonical, head, "--", MANIFEST)
    return any(out.split("\0"))


def changed_paths(clone: str, base: str, head: str) -> list[str]:
    """The PR's own changes: from the merge base of `base` and `head` to `head`."""
    out = chain.git(clone, "diff", "--name-only", "-z", "--no-renames", f"{base}...{head}")
    return [path for path in out.split("\0") if path]


def automatic(row: dict[str, Any]) -> bool:
    """Whether an input is an automatic bump's approval (`Controller._waiting` never draws one). An
    admin's own `r+` of the same head (`evidence.admin_reapproval`) takes it over: from then on it is
    an ordinary admin approval, admitted as any other, and the attempt lets it go (`taken_over`)."""
    if EVIDENCE_KIND not in (row.get("evidence") or ""):
        return False
    evidence = _evidence(row)
    return evidence.get("kind") == EVIDENCE_KIND and not evidence.get("admin_reapproval")


def taken_over(row: dict[str, Any]) -> bool:
    evidence = _evidence(row)
    return evidence.get("kind") == EVIDENCE_KIND and bool(evidence.get("admin_reapproval"))


def vouches(ctl, row: dict[str, Any], head: str) -> bool:
    """Admission's check that a `bump_auto` approval is this pass's live one: the record names this PR,
    head and input, and no withdrawal of it has begun."""
    record = ctl._state(ACTIVE)
    return bool(
        record
        and automatic(row)
        and not record.get("withdrawing")
        and record.get("number") == row["number"]
        and record.get("head") == head == row["head_sha"]
        and record.get("input_id") in (None, row["id"])
        and (not record.get("toolchain") or bool(ctl.setting("bump_auto_toolchain")))
    )


def refuse(ctl, row: dict[str, Any], now: float) -> bool:
    """Admission found the attempt's approval no longer passes its checks: record the attempt's
    withdrawal (so nothing stages it meanwhile; the next pass carries it out). False when no attempt
    names this input, and the caller withdraws it itself."""
    record = ctl._state(ACTIVE)
    if (
        not record
        or record.get("number") != row["number"]
        or record.get("head") != row["head_sha"]
        or record.get("input_id") not in (None, row["id"])
    ):
        return False
    if record.get("withdrawing"):
        return True
    cause = "toolchain-off" if record.get("toolchain") and not ctl.setting("bump_auto_toolchain") else "refused"
    record["withdrawing"] = {"at": now, "cause": cause, "batch_id": record.get("batch_id"), "version": 0, "kept": []}
    with ctl.store.transaction():
        ctl._set_state(ACTIVE, record)
        ctl.store.journal(now, f"bump-auto-{cause}", record.get("batch_id"), number=record["number"])
    return True


def ours(ctl, record: dict[str, Any]) -> dict[str, Any] | None:
    """The PR's current live input when it is this attempt's automatic approval, else None. Every
    withdrawal acts by PR number, so it runs only while the PR's input is still the attempt's own: a
    newer manual approval is never withdrawn or cancelled."""
    row = ctl._input_for(record["number"])
    if (
        row is None
        or row["state"] not in LIVE
        or not automatic(row)
        or row["head_sha"] != record["head"]
        or record.get("input_id") not in (None, row["id"])
    ):
        return None
    return row


def requested(ctl, row: dict[str, Any]) -> bool:
    """Whether the input already holds an emergency request or the emergency batch."""
    if ctl._emergency_requested(row):
        return True
    batch = ctl._emergency_batch()
    return batch is not None and ctl._emergency_input(batch) == row["id"]


# --- the pass ------------------------------------------------------------------------------------


def run(ctl, now: float) -> None:
    """One pass, from the controller's tick with its lock held."""
    record = ctl._state(ACTIVE)
    if record:
        _follow(ctl, record, now)
        return
    reason = blocker(ctl, now)
    if reason is not None:
        _skip(ctl, reason, now)
        return
    if now - (ctl._state(CHECKED) or 0) < CHECK_SECONDS:
        return
    ctl._set_state(CHECKED, now)
    _try_start(ctl, now)


def _skip(ctl, reason: str, now: float) -> None:
    current = ctl._state(SKIP)
    if not current or current.get("reason") != reason:
        ctl._set_state(SKIP, {"reason": reason, "since": now})


def _try_start(ctl, now: float) -> None:
    repo = ctl.repository
    try:
        with ctl._lock.unlocked():
            pulls = ctl.source.bot_pull_requests(repo, APP_SLUG)
    except Exception as error:  # noqa: BLE001 - the next check searches again
        _skip(ctl, f"the bump PR search failed: {error}"[:300], now)
        return
    bumps = [pull for pull in pulls if pull.head_ref.startswith(BUMP_PREFIX)]
    if not bumps:
        _skip(ctl, "no open bump PR", now)
        return
    if len(bumps) > 1:
        _skip(ctl, "more than one open bump PR: " + ", ".join(f"#{p.number}" for p in bumps), now)
        return
    pull = bumps[0]
    reason = unsuitable(ctl, pull)
    if reason is None:
        existing = ctl._input_for(pull.number)
        if existing is not None and existing["state"] in LIVE:
            reason = f"#{pull.number} is already approved in the queue"
    canonical = ctl._canonical
    if reason is None and not canonical:
        reason = f"{ctl.canonical_branch} is not known yet"
    if reason is not None:
        _skip(ctl, reason, now)
        return
    try:
        with ctl._lock.unlocked():
            if not ctl._fetch_head(pull.number, pull.head_sha):
                raise chain.ChainError(f"head {pull.head_sha[:12]} could not be fetched")
            paths = changed_paths(ctl.clone, canonical, pull.head_sha)
    except chain.ChainError as error:
        _skip(ctl, f"#{pull.number}'s changes could not be read: {error}"[:300], now)
        return
    toolchain = bool(ctl.setting("bump_auto_toolchain"))
    reason = path_problem(paths, toolchain=toolchain)
    if reason is None:
        try:
            with ctl._lock.unlocked():
                moved = pins_moved(ctl.clone, canonical, pull.head_sha)
        except chain.ChainError as error:
            _skip(ctl, f"#{pull.number}'s pins could not be compared with {ctl.canonical_branch}: {error}"[:300], now)
            return
        if not moved:
            reason = f"its {MANIFEST} already matches {ctl.canonical_branch}, so it bumps nothing"
    if reason is None:
        try:
            with ctl._lock.unlocked():
                base = chain.git(ctl.clone, "merge-base", canonical, pull.head_sha).strip()
                guard = diff_guard.violations(ctl.clone, base, pull.head_sha)
        except chain.ChainError as error:
            _skip(ctl, f"#{pull.number}'s diff could not be measured: {error}"[:300], now)
            return
        if guard:
            # Staging's own diff guards (which already exempt a Lake-pin bump from the review-size line
            # caps), before it takes the lane.
            reason = "its diff fails the diff guards: " + "; ".join(guard)[:200]
    if reason is not None:
        _skip(ctl, f"#{pull.number}: {reason}", now)
        return
    try:
        with ctl._lock.unlocked():
            live = ctl.source.fetch_pr(repo, pull.number)
    except Exception as error:  # noqa: BLE001 - the next check reads it again
        _skip(ctl, f"#{pull.number} could not be read: {error}"[:300], now)
        return
    if live.head_sha != pull.head_sha:
        _skip(ctl, f"#{pull.number} moved on while it was checked", now)
        return
    reason = changed(ctl, live)
    if reason is not None:
        _skip(ctl, reason, now)
        return
    # The reads above ran unlocked: decide again on what the queue looks like now.
    now = ctl.clock()
    reason = blocker(ctl, now)
    if reason is not None:
        _skip(ctl, reason, now)
        return
    cap = int(ctl.setting("bump_auto_max_seconds"))
    record = {
        "number": pull.number,
        "head": pull.head_sha,
        "head_ref": pull.head_ref,
        "title": pull.title,
        "files": len(paths),
        "toolchain": TOOLCHAIN in paths,
        "input_id": None,
        "requested": False,
        "started_at": now,
        "cap_at": now + cap,
        "held_at": None,
        "why": _why(ctl, pull, paths, now),
    }
    with ctl.store.transaction():
        # Written before the approval, so admission can recognise it however soon it evaluates.
        ctl._set_state(ACTIVE, record)
        ctl._set_state(SKIP, None)
        ctl.store.journal(
            now, "bump-auto-start", number=pull.number, head=pull.head_sha, files=len(paths), cap_at=record["cap_at"]
        )
    _advance_start(ctl, record, now, pull=live)


def _why(ctl, pull, paths, now: float) -> list[str]:
    last = ctl._state(LAST)
    start, end = int(ctl.setting("bump_auto_window_start_hour")), int(ctl.setting("bump_auto_window_end_hour"))
    return [
        "`bump_auto_emergency` is on and `bump_auto_blocked` is off",
        f"this is the only open bump PR, and it changes {len(paths)} files: `{LIBRARY}` and `{MANIFEST}`"
        + (f" and `{TOOLCHAIN}` (`bump_auto_toolchain` is on)" if TOOLCHAIN in paths else f", not `{TOOLCHAIN}`"),
        "no other emergency is active and the queue is not stalled",
        f"it is {_when(now)}, inside the window {start:02d}:00 to {end:02d}:00 UTC",
        f"the previous automatic bump ended {_when(last['ended_at'])}"
        if last
        else "there has been no automatic bump before",
    ]


def _advance_start(ctl, record: dict[str, Any], now: float, *, pull=None, resumed: bool = False) -> None:
    """Approve the recorded head and request the emergency lane. A refusal of either ends the attempt
    before it started, with no block. A start cut short by a restart is finished only when its request
    was already made; otherwise its approval is withdrawn and the next check starts afresh, on a new
    read of the PR."""
    repo, number, head = ctl.repository, record["number"], record["head"]
    if resumed:
        row = ours(ctl, record)
        if row is not None and requested(ctl, row):
            record["input_id"] = row["id"]
        else:
            if row is not None:
                ctl._withdraw(repo, number, "unapproved", ACTOR, remove_member=True)
            _abandon(ctl, record, "a start cut short by a restart was undone", now)
            return
    else:
        row = ctl._input_for(number)
        if row is not None and row["state"] in LIVE:
            _abandon(ctl, record, f"#{number} was approved by someone else meanwhile", now)
            return
        evidence = {
            "kind": EVIDENCE_KIND,
            "actor_login": ACTOR,
            "actor_id": 0,
            "admin": False,
            "created_at": datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "head_sha": head,
            "command": "automatic Mathlib bump (`bump_auto_emergency`)",
        }
        result = ctl.approve(repo, number, head, REVIEWER, 0, evidence, pull=pull)
        row = result.get("input")
        if not result.get("accepted") or row is None or not automatic(row) or row["head_sha"] != head:
            # Refused, or an approval made meanwhile by someone else (`already-approved`): not ours.
            _abandon(ctl, record, f"the approval of #{number} was refused ({result.get('reason')})", now)
            return
        record["input_id"] = row["id"]
        ctl._set_state(ACTIVE, record)
        # The request and the record saying it was made commit together, so a restart never finds a
        # request the record does not know about.
        with ctl.store.transaction():
            request = ctl.request_emergency(
                repo,
                number,
                ACTOR,
                surface="bump-auto",
                reason="automatic Mathlib bump (`bump_auto_emergency`)",
                live_head=head,
            )
            made = request.get("accepted") or request.get("reason") == "already-requested"
            if made:
                ctl._set_state(ACTIVE, {**record, "requested": True})
                _announce_start(ctl, {**record, "requested": True}, now)
        if not made:
            if ours(ctl, record) is not None:
                ctl._withdraw(repo, number, "unapproved", ACTOR, remove_member=True)
            _abandon(ctl, record, f"the emergency lane refused #{number} ({request.get('reason')})", now)
            return
    record["requested"] = True
    if resumed:
        # A record from before the request and the record were committed together.
        with ctl.store.transaction():
            ctl._set_state(ACTIVE, record)
            _announce_start(ctl, record, now)


def _announce_start(ctl, record: dict[str, Any], now: float) -> None:
    """The start's journal entry, comment and escalation, written with the request that starts it."""
    number, head = record["number"], record["head"]
    ctl.store.journal(now, "bump-auto-started", number=number, head=head, input_id=record["input_id"])
    _comment(
        ctl,
        number,
        f"started:{record['input_id']}",
        "\n".join(
            [
                f":robot: The merge queue started an automatic Mathlib bump: it approved this PR at "
                f"`{head[:12]}` and asked the emergency lane to land it next, in a batch of its own. "
                "Staging builds it on the current `main`, and the queue's repair fixes breakage in place, "
                "as for `gerat r+` and `gerat emergency` by an admin.",
                "",
                "Why now:",
                *(f"- {line}" for line in record["why"]),
                "",
                f"If it has not landed by {_when(record['cap_at'])}, the queue withdraws it as "
                "`gerat emergency-` and `gerat r-` would, keeps the repair work, and pauses automatic bumps "
                "until an admin clears `bump_auto_blocked`. `gerat emergency-` ends it sooner, and "
                "pauses automatic bumps the same way.",
            ]
        ),
    )
    ctl._record_escalation(
        "bump-auto-started",
        {"id": None, "version": 0},
        now,
        cause=f"automatic Mathlib bump of {ctl._source_pr(number)} at {head[:12]}: " + "; ".join(record["why"]),
        detail=f"approved it and requested the emergency lane; withdrawn at {_when(record['cap_at'])} unless it lands",
        key=f"bump-auto-started:{record['input_id']}",
        counted=False,
    )


def _abandon(ctl, record: dict[str, Any], reason: str, now: float) -> None:
    """An attempt that never reached the emergency lane: forget it, without a gap or a block."""
    with ctl.store.transaction():
        ctl._set_state(ACTIVE, None)
        ctl.store.journal(now, "bump-auto-abandoned", number=record["number"], head=record["head"], reason=reason)
    _skip(ctl, reason, now)


def _follow(ctl, record: dict[str, Any], now: float) -> None:
    """The attempt in flight: note when it holds the head, end it when its input ends, withdraw it at
    the time cap."""
    if record.get("withdrawing"):
        _finish_withdrawal(ctl, record, now)
        return
    if not record.get("requested"):
        _advance_start(ctl, record, now, resumed=True)
        record = ctl._state(ACTIVE)
        if not record or not record.get("requested"):
            return
        # Finished: go on to the checks below in this same pass (a restart may have passed the cap).
    number = record["number"]
    row = ctl.store.row("inputs", {"id": record["input_id"]})
    if row is None:
        _end(ctl, record, "lost", "its queue input is gone", now, block=True)
        return
    if row["state"] == "landed":
        _end(ctl, record, "landed", "it landed", now, block=False)
        return
    if _external(row):
        # Merged by hand outside the queue: not a failure of the attempt.
        _end(ctl, record, "landed-externally", f"it was {row['reason'].replace('-', ' ')}", now, block=False)
        return
    if row["state"] in LIVE and taken_over(row):
        _end(ctl, record, "taken-over", "an admin approved it by hand, which takes it over", now, block=False)
        return
    if row["state"] == "cancelled":
        held = record.get("held_at") is not None
        # Only a textual conflict found when its batch was built, before it held anything, is not a
        # failure worth a person's look; every other end pauses automatic bumps.
        block = held or row["reason"] != "conflicts-with-main"
        _end(
            ctl,
            record,
            "ended",
            f"its approval ended ({row['reason']})" + (" after its batch held the head" if held else ""),
            now,
            block=block,
        )
        return
    batch = ctl._emergency_batch()
    ours = batch if batch is not None and ctl._emergency_input(batch) == row["id"] else None
    if record.get("held_at") is None:
        why = _no_longer(ctl, record, ours)
        if why == "unreadable":
            ctl._reasons.append(f"automatic bump #{number}: its pins could not be compared with main; read again")
            return
        if why is not None:
            # Before it holds the head (or on the pass it is first seen there): `main` moved, or a
            # setting changed, since the start. Withdraw it, without a block.
            _begin_withdrawal(ctl, record, ours, why, now)
            return
    if ours is not None and ours["state"] == "head" and record.get("held_at") is None:
        record["held_at"] = now
        record["batch_id"] = ours["id"]
        with ctl.store.transaction():
            ctl._set_state(ACTIVE, record)
            ctl.store.journal(now, "bump-auto-head", ours["id"], number=number)
    if ours is None and not ctl._emergency_requested(row):
        # Its emergency request was withdrawn (`gerat emergency-`, or the queue ended the batch) while
        # the approval stands: withdraw that too, durably, so the bump never joins an ordinary batch
        # (`Controller._waiting` also never draws it meanwhile).
        _begin_withdrawal(ctl, record, None, "emergency-withdrawn", now)
        return
    if now < record["cap_at"]:
        ctl._reasons.append(
            f"automatic bump #{number} is in the emergency lane; withdrawn at {repair_stall.clock(record['cap_at'])} unless it lands"
        )
        return
    if ours is not None and _landing(ctl, ours):
        ctl._reasons.append(f"automatic bump #{number} passed its time cap while landing; it is left to land")
        return
    _begin_withdrawal(ctl, record, ours, "time-cap", now)


def _external(row: dict[str, Any] | None) -> bool:
    return (
        row is not None and row["state"] == "cancelled" and row["reason"] in ("merged-externally", "landed-externally")
    )


def _no_longer(ctl, record: dict[str, Any], batch: dict[str, Any] | None) -> str | None:
    """Why an attempt that has not yet held the head may no longer go on, as a withdrawal cause."""
    if record.get("toolchain") and not ctl.setting("bump_auto_toolchain"):
        return "toolchain-off"
    base = batch["base"] if batch is not None and batch["state"] == "head" else ctl._canonical
    if base and base != record.get("pins_checked_on"):
        try:
            with ctl._lock.unlocked():
                moved = pins_moved(ctl.clone, base, record["head"])
        except chain.ChainError:
            return "unreadable"
        if not moved:
            return "pins-on-main"
        record["pins_checked_on"] = base
        ctl._set_state(ACTIVE, record)
    return None


# Withdrawal causes that are not a failure of the attempt: they end it without a block.
UNBLOCKED = {
    "toolchain-off": "`bump_auto_toolchain` was turned off before it held the head",
    "pins-on-main": f"`main` already has its Mathlib pins ({MANIFEST})",
}


def _begin_withdrawal(ctl, record: dict[str, Any], batch: dict[str, Any] | None, cause: str, now: float) -> None:
    """Record the withdrawal first, so a pass cut short is finished by the next one, then do it."""
    kept = _kept_refs(ctl, batch) if batch is not None else []
    record["withdrawing"] = {
        "at": now,
        "cause": cause,
        "batch_id": batch["id"] if batch is not None else record.get("batch_id"),
        "version": batch["version"] if batch is not None else 0,
        "kept": kept,
    }
    with ctl.store.transaction():
        ctl._set_state(ACTIVE, record)
        ctl.store.journal(
            now,
            f"bump-auto-{cause}",
            record["withdrawing"]["batch_id"],
            number=record["number"],
            started_at=record["started_at"],
            kept=kept,
        )
    _finish_withdrawal(ctl, record, now)


def _landing(ctl, batch: dict[str, Any]) -> bool:
    """The emergency batch is about to land: its current attempt passed, or a promotion is pending."""
    attempt = ctl._current_attempt(batch)
    if attempt is not None and attempt["outcome"] == "pass":
        return True
    return bool(
        ctl.store.query(
            "SELECT 1 FROM outbox WHERE kind='promote' AND state='pending' AND key LIKE ? LIMIT 1",
            (f"promote:{batch['id']}:%",),
        )
    )


def _kept_refs(ctl, batch: dict[str, Any]) -> list[str]:
    """The refs that keep the batch's repair work: its own, and its tasks' latest retained submissions."""
    kept = [f"{ctl.batch_ref(batch['id'], batch['version'])} at {batch['tip']}"]
    for task in ctl.store.rows("tasks", {"batch_id": batch["id"]}, order="id DESC", limit=4):
        for submission in ctl.store.rows("submissions", {"task_id": task["id"]}, order="id DESC", limit=2):
            if submission["retained_ref"]:
                kept.append(f"{submission['retained_ref']} at {submission['tip']}")
    return kept[:6]


def _finish_withdrawal(ctl, record: dict[str, Any], now: float) -> None:
    """The recorded withdrawal's steps, `gerat emergency-` then `gerat r-`, each a no-op once done."""
    repo, number = ctl.repository, record["number"]
    cancelled: dict[str, Any] = {}
    withdrawal: dict[str, Any] = {"reason": "not-ours"}
    if ours(ctl, record) is not None:
        # Only while the PR's input is still this attempt's: once it ended, or the PR has a newer,
        # manual approval, there is nothing of the attempt's to cancel or withdraw.
        cancelled = ctl.cancel_emergency(repo, number, ACTOR, surface="bump-auto")
    if cancelled.get("reason") == "promotion-pending" and record["withdrawing"].get("cause") == "time-cap":
        # It began landing after the decision: let it, and follow it as before.
        record.pop("withdrawing", None)
        ctl._set_state(ACTIVE, record)
        ctl._reasons.append(f"automatic bump #{number} began landing at its time cap; it is left to land")
        return
    if ours(ctl, record) is not None:
        withdrawal = ctl._withdraw(repo, number, "unapproved", ACTOR, remove_member=True)
    row = ctl.store.row("inputs", {"id": record["input_id"]}) if record.get("input_id") else None
    if row is not None and row["state"] == "landed":
        _end(ctl, record, "landed", "it landed at its time cap", now, block=False)
        return
    if _external(row):
        _end(ctl, record, "landed-externally", f"it was {row['reason'].replace('-', ' ')}", now, block=False)
        return
    if row is not None and row["state"] in LIVE and taken_over(row):
        _end(ctl, record, "taken-over", "an admin approved it by hand, which takes it over", now, block=False)
        return
    if row is not None and row["state"] in LIVE:
        # `_withdraw` refused (a claimed or sealed batch, say): try again on the next pass. The record
        # stays, so `vouches` is false and admission no longer keeps the approval either.
        ctl._reasons.append(f"automatic bump #{number}: its withdrawal is pending ({withdrawal.get('reason')})")
        return
    kept = record["withdrawing"].get("kept") or []
    if record["withdrawing"].get("cause") in UNBLOCKED:
        cause = record["withdrawing"]["cause"]
        _end(ctl, record, cause, UNBLOCKED[cause], now, block=False, kept=kept)
        return
    if record["withdrawing"].get("cause") == "refused":
        detail = "its approval no longer passed admission's checks (the PR, its paths, a hold label or the bump check)"
        _end(ctl, record, "refused", detail, now, block=True, kept=kept)
        return
    if record["withdrawing"].get("cause") == "emergency-withdrawn":
        detail = "its emergency request was withdrawn before it landed"
        _end(ctl, record, "emergency-withdrawn", detail, now, block=True, kept=kept)
        return
    cap = repair_stall.duration(record["cap_at"] - record["started_at"])
    _end(ctl, record, "withdrawn", f"it had not landed {cap} after it started", now, block=True, kept=kept)


def _end(
    ctl, record: dict[str, Any], outcome: str, detail: str, now: float, *, block: bool, kept: list[str] | None = None
) -> None:
    number = record["number"]
    withdrawing = record.get("withdrawing") or {}
    batch_id = withdrawing.get("batch_id") or record.get("batch_id")
    last = {
        "number": number,
        "head": record["head"],
        "started_at": record["started_at"],
        "held_at": record.get("held_at"),
        "ended_at": now,
        "outcome": outcome,
        "detail": detail,
        "blocked": block,
    }
    with ctl.store.transaction():
        ctl._set_state(LAST, last)
        ctl._set_state(ACTIVE, None)
        ctl.store.journal(
            now, "bump-auto-ended", batch_id, number=number, outcome=outcome, detail=detail, blocked=block
        )
        if block:
            # In the same transaction as the end, so no crash loses the block.
            ctl.store.set_setting("bump_auto_blocked", True, ACTOR, now)
            ctl.store.journal(now, "setting", key="bump_auto_blocked", value=True, actor=ACTOR)
        _announce_end(ctl, record, outcome, detail, now, block=block, kept=kept, batch_id=batch_id)


def _announce_end(
    ctl, record: dict[str, Any], outcome: str, detail: str, now: float, *, block: bool, kept, batch_id
) -> None:
    """The end's comment and escalation, queued in `_end`'s transaction so a restart loses neither."""
    number = record["number"]
    withdrawing = record.get("withdrawing") or {}
    paused = (
        "Automatic bumps are paused until an admin runs `tauceti-queue settings set bump_auto_blocked false`."
        if block
        else f"The next automatic bump may start from {_when(now + int(ctl.setting('bump_auto_min_gap_seconds')))}."
    )
    if outcome == "withdrawn":
        body = [
            f":robot: The merge queue withdrew this automatic Mathlib bump: {detail} (by {_when(record['cap_at'])}). "
            + (
                f"It ended emergency batch {batch_id} as `gerat emergency-` would"
                if batch_id
                else "It withdrew the emergency request as `gerat emergency-` would"
            )
            + ", and withdrew the approval as `gerat r-` would.",
        ]
        if kept:
            body += ["", "The repair work so far is kept in these refs:", "", *(f"- `{line}`" for line in kept)]
        body += ["", paused]
    elif outcome in ("landed", "landed-externally"):
        body = None  # the queue's own landing comment, or the merge itself, says so
    else:
        body = [f":robot: This automatic Mathlib bump ended without landing: {detail}.", "", paused]
    if body is not None:
        _comment(ctl, number, f"{outcome}:{record['input_id']}", "\n".join(body))
    ctl._record_escalation(
        f"bump-auto-{outcome}",
        {"id": batch_id, "version": withdrawing.get("version", 0)},
        now,
        cause=f"automatic Mathlib bump of {ctl._source_pr(number)} at {record['head'][:12]}, started {_when(record['started_at'])}: {detail}",
        detail=paused if outcome not in ("landed", "landed-externally") else "nothing; it landed",
        lines=kept or [],
        key=f"bump-auto-{outcome}:{record['input_id']}",
        counted=block,
        extra={"number": number, "kept": kept or []},
    )


def _comment(ctl, number: int, key: str, body: str) -> None:
    if not ctl.setting("publication_enabled"):
        return
    from .controller import COMMENT_MARKER

    marker = f"<!-- {COMMENT_MARKER} bump-auto:{key} -->"
    ctl._enqueue("comment", f"bump-auto:{key}", {"number": number, "body": body + "\n\n" + marker, "marker": marker})


def _evidence(row: dict[str, Any]) -> dict[str, Any]:
    from .store import loads

    value = loads(row["evidence"], {})
    return value if isinstance(value, dict) else {}


def _when(at: float) -> str:
    return f"{time.strftime('%H:%M UTC', time.gmtime(at))} ({repair_stall.clock(at)})"


# --- status --------------------------------------------------------------------------------------


def status(ctl) -> dict[str, Any]:
    """`status.bump_auto`: the switches, the attempt in flight, the last one, and why none starts."""
    return {
        "enabled": bool(ctl.setting("bump_auto_emergency")),
        "toolchain": bool(ctl.setting("bump_auto_toolchain")),
        "blocked": bool(ctl.setting("bump_auto_blocked")),
        "window_utc": [int(ctl.setting("bump_auto_window_start_hour")), int(ctl.setting("bump_auto_window_end_hour"))],
        "active": ctl._state(ACTIVE),
        "last": ctl._state(LAST),
        "waiting": ctl._state(SKIP),
    }


def alerts(ctl) -> list[str]:
    if not ctl.setting("bump_auto_blocked"):
        return []
    last = ctl._state(LAST) or {}
    what = f" after #{last['number']}: {last['detail']}" if last.get("number") else ""
    return [
        f"automatic Mathlib bumps are paused (`bump_auto_blocked`){what}; "
        "clear with `tauceti-queue settings set bump_auto_blocked false`"
    ]
