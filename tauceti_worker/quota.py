"""tauceti_worker.quota — the subscription pacer: read Codex/Claude usage and credentials and decide
which model may run now, plus the isolated-home credential mirroring."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import math
import os
import random
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import tomllib
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from pathlib import Path
from uuid import uuid4

from . import oauth as credential_refresh
from .config import Config, NoProgress, log
from .constants import AGY_CMD, ALLOWED_TASKS, AUTHORING_DEFAULTS, POLL, SANDBOX_DEFAULT
from .github import GitHubError


class LocalUsageUnavailable(Exception):
    """An explicitly cache-only selection needs its ordinary scheduled refresh."""


CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"

CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"

CLAUDE_BETA = "oauth-2025-04-20"

SESSION_WINDOW_S = 5 * 3600

WEEK_WINDOW_S = 7 * 24 * 3600

QUOTA_TTL = {"codex": 600, "claude": 3600, "agy": 600}

# Poll Claude's usage endpoint independently of model requests. A loop's request to refresh means
# "refresh if older than this", shared across workers, rather than once per round.
CLAUDE_USAGE_REFRESH_S = 20 * 60

# Headerless failures use bounded backoff. An explicit Retry-After is authoritative for
# telemetry requests; it does not prohibit model work under --ignore-quota.
RATE_LIMIT_RECHECK_MAX_S = 15 * 60
_TRANSIENT_USAGE_STATUSES = frozenset({408, 429, 500, 502, 503, 504, 529})
# An implausible header or corrupt local deadline must not park unattended workers
# indefinitely. Real usage-endpoint cooldowns up to one day are honored in full.
USAGE_RETRY_AFTER_SANITY_S = 24 * 3600

# This process's copy of every cooldown it started, keyed (cache dir, provider, account key) and holding
# {until, wait, code}. The on-disk record is what other callers see; this keeps the protection when the
# cache directory cannot be written.
_COOLDOWNS: dict[tuple[str, str, str], dict] = {}

# Tolerance on a Claude reset clock that reads as already elapsed. Inside it we still treat the window
# as live (it is about to roll); beyond it the endpoint is describing a window that has already ended,
# so its usage figure no longer paces the current one (see _claude_record_state).
CLAUDE_RESET_SKEW_S = 60

# How early the pacer rotates its own Claude access token, and how often it may contact the token
# endpoint about one credential. An unattended `work --loop` otherwise stalls indefinitely once the
# token expires: every poll reads HTTP 401 and waits for a human who is not there. The retry bound
# matters because `claude()` is also called by the dashboard, which polls far faster than the loop —
# a credential that cannot be rotated at all must not turn into a request flood.
CLAUDE_REFRESH_SKEW_S = 5400
CLAUDE_REFRESH_RETRY_S = 600

# The same two bounds for the operator's Codex credential. An isolated worker's codex holds a
# placeholder refresh token and cannot renew mid-round, so the skew has to outlast any
# $TAUCETI_ROUND_TIMEOUT; two days of a ten-day access token leaves that margin.
CODEX_REFRESH_SKEW_S = 48 * 3600
CODEX_REFRESH_RETRY_S = 600

# Codex's administrator layers (codex-rs/config/src/loader): the system config sits below the user's
# config.toml, the requirements files above it, and a forced managed preference under this directory
# (per user one level down) can set either.
CODEX_SYSTEM_CONFIG = Path("/etc/codex/config.toml")
CODEX_REQUIREMENT_FILES = (Path("/etc/codex/requirements.toml"), Path("/etc/codex/managed_config.toml"))
CODEX_MANAGED_PREFERENCES = Path("/Library/Managed Preferences")
# The ChatGPT plans for which Codex fetches no cloud policy (0.160.0 `cloud_config_eligible_auth` in
# codex-rs/cloud-config/src/service.rs; 0.167.1 `ChatGptSource::auth` in .../chatgpt.rs). That policy
# can set the store, as a default below the user's config.toml or as a requirement above it, and is
# fetched on demand, so a credential whose plan is neither listed here nor named in
# $TAUCETI_CODEX_REFRESH_PLANS is never renewed, whatever the user's config.toml says.
CODEX_NO_CLOUD_POLICY_PLANS = frozenset(
    {
        "free",
        "go",
        "plus",
        "pro",
        "prolite",
        "promax",
        "team",
        "self_serve_business_prolite",
        "self_serve_business_usage_based",
    }
)


# How long a renewing read waits for another TauCeti process's refresh of the same Codex credential
# before giving up for this poll. Stop signals are held from the wait to the save, so this bounds how
# long a stop can be delayed.
CODEX_REFRESH_LOCK_WAIT_S = 20


def _same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return Path(os.path.abspath(a)) == Path(os.path.abspath(b))


def _codex_credential_target(path: Path) -> Path | None:
    """The file a renewal of `path` must rewrite: its final target when it is a symlink, so the link
    survives and every alias shares one lock and one set of markers. None, with a log line, for a
    hard-linked file: replacing one name would leave the consumed refresh token under the others,
    which is why Codex refuses them too. A missing file passes through; the caller finds it unrenewable."""
    try:
        target = path.resolve(strict=True)
        links = os.stat(target).st_nlink
    except OSError:
        return path
    if links > 1:
        log(f"codex credential: not renewing ({target} is hard-linked; renewing one name would strand the others)")
        return None
    return target


def codex_auto_refresh(value: str | None) -> bool:
    """$TAUCETI_CODEX_AUTO_REFRESH: `1` lets the worker renew the operator's Codex credential, unset,
    empty or `0` does not; anything else raises ValueError, so a misspelt opt-in is not silently off."""
    if value in (None, "", "0"):
        return False
    if value == "1":
        return True
    raise ValueError(f"$TAUCETI_CODEX_AUTO_REFRESH={value!r}: expected 1 or 0")


def codex_refresh_plans(value: str | None) -> frozenset[str]:
    """The plans $TAUCETI_CODEX_REFRESH_PLANS adds to CODEX_NO_CLOUD_POLICY_PLANS: comma-separated plan
    strings exactly as Codex's tokens spell them. Unset or empty adds none; anything else that is not
    such a list raises ValueError."""
    if not value:
        return frozenset()
    plans = value.split(",")
    bad = [p for p in plans if not re.fullmatch(r"[a-z0-9_]+", p)]
    if bad:
        raise ValueError(
            f"$TAUCETI_CODEX_REFRESH_PLANS={value!r}: expected comma-separated lowercase plan names, got {bad[0]!r}"
        )
    return frozenset(plans)


# Shared TauCeti usage observations live beside the credential source.
CLAUDE_QUOTA_DIRNAME = ".tauceti-quota"


# --- pacing curve --------------------------------------------------------------------------------
# The pacer decides a window is "under pace" while used% stays under a BUDGET that grows with elapsed
# time. The operator supplies that budget as piecewise-linear "time%:budget%" control points via
# $TAUCETI_PACE / --pace, e.g. "0:10,50:70,90:90": allow 10% immediately, ramp to 70% by the halfway
# mark and 90% by 90% of the window, then (unspecified time 100 defaults to budget 100) ramp to the full
# quota by the deadline. Budget is a % of quota and MAY exceed 100 (a value >=100 means "no cap" — used%
# can't exceed 100 anyway). This shapes only the soft PACE; a window at 100% used is still 'exhausted',
# and missing/limit-reached data still fail-closed, both independent of the curve.
#
# The default (nothing set) is "60:40": spend at two thirds of clock rate through the first 60% of a
# window, then ramp to the full quota by the reset. It holds usage below the identity line at every
# point, so a window that would otherwise burn out early keeps a reserve for the work that arrives late
# in the window, while still permitting the whole quota before the window rolls.
# The older default, the identity line used% < elapsed%, is still one spec away: `--pace 0:0,100:100`.
#
# $TAUCETI_PACE_CLAUDE / $TAUCETI_PACE_CODEX / $TAUCETI_PACE_AGY (--pace-claude / --pace-codex /
# --pace-agy) give one provider's windows a curve of their own; a provider without one paces on $TAUCETI_PACE.
_DEFAULT_PACE = [(0.0, 0.0), (60.0, 40.0), (100.0, 100.0)]

PACE_PROVIDERS = ("claude", "codex", "agy")

_PACE_CACHE: dict[str, list[tuple[float, float]]] = {}


def parse_pace_curve(spec: str | None) -> list[tuple[float, float]]:
    """Parse "t:b,t:b,..." into sorted (time%, budget%) control points, filling the endpoints the
    operator omits: time 0 -> budget 0, time 100 -> budget 100 (full quota by the deadline). An empty /
    None spec is _DEFAULT_PACE. Raises ValueError on a malformed spec so the CLI can reject it up
    front."""
    pts: dict[float, float] = {}
    for tok in (t.strip() for t in (spec or "").split(",")):
        if not tok:
            continue
        if ":" not in tok:
            raise ValueError(f"pace point {tok!r} is not in 'time:budget' form (e.g. 50:70)")
        ts, bs = tok.split(":", 1)
        try:
            t, b = float(ts), float(bs)
        except ValueError as e:
            raise ValueError(f"pace point {tok!r} has a non-numeric value") from e
        if not math.isfinite(t) or not math.isfinite(b):  # float() accepts nan/inf/1e999 — reject them
            raise ValueError(f"pace point {tok!r} has a non-finite value")
        if not 0 <= t <= 100:
            raise ValueError(f"pace time {t} is outside 0..100 in {tok!r}")
        if b < 0:
            raise ValueError(f"pace budget {b} must be >= 0 in {tok!r}")
        if t in pts and pts[t] != b:
            raise ValueError(f"pace time {t} given twice with different budgets ({pts[t]} and {b})")
        pts[t] = b
    if not pts:
        # No usable points: a blank/whitespace spec means "unset" (the default curve); a spec with real
        # structure that parsed to nothing (e.g. "," or ",,") is a typo, not a request for the default —
        # reject it loudly.
        if (spec or "").strip():
            raise ValueError(f"no pace points in {spec!r} (want time:budget, e.g. 0:10,50:70)")
        return list(_DEFAULT_PACE)
    pts.setdefault(0.0, 0.0)
    pts.setdefault(100.0, 100.0)
    return sorted(pts.items())


def pace_env(provider: str) -> str:
    """The variable holding `provider`'s own curve."""
    return f"TAUCETI_PACE_{provider.upper()}"


def effective_pace_specs(environ=None) -> dict[str, str]:
    """Resolved provider curves for status, using the same specificity as the pacer."""
    env = os.environ if environ is None else environ
    fallback = (env.get("TAUCETI_PACE") or "").strip() or "60:40"
    return {provider: (env.get(pace_env(provider)) or "").strip() or fallback for provider in PACE_PROVIDERS}


def pace_curve(provider: str | None = None) -> list[tuple[float, float]]:
    """The active pacing curve from $TAUCETI_PACE (read live so --pace / the TUI and loop children all
    see it; parse cached per raw spec). With `provider`, that provider's own variable (see pace_env) is
    the spec when it is set and not blank.

    A malformed spec cannot reach here through a sanctioned path: the CLI rejects each variable for every
    subcommand and each flag in resolve_pace, and a worker's curves from workers.toml arrive as flags.
    This fallback is the last-resort guard for a path that outlives or bypasses that validation, and it
    substitutes the DEFAULT curve — stricter than the identity line the pacer used to fall back on, but
    not provably stricter than whatever the operator was reaching for. That is the trade: pace on a known
    curve rather than crash the pacer, and let validation stay the thing that catches typos."""
    own = (os.environ.get(pace_env(provider)) or "").strip() if provider in PACE_PROVIDERS else ""
    raw = own or os.environ.get("TAUCETI_PACE", "") or ""
    if raw not in _PACE_CACHE:
        try:
            _PACE_CACHE[raw] = parse_pace_curve(raw)
        except ValueError:
            _PACE_CACHE[raw] = list(_DEFAULT_PACE)
    return _PACE_CACHE[raw]


def pace_budget(curve: list[tuple[float, float]], elapsed: float) -> float:
    """The max allowed used% at this elapsed%, linearly interpolated over `curve` (sorted, spanning
    time 0..100)."""
    e = max(0.0, min(100.0, elapsed))
    prev_t, prev_b = curve[0]
    for t, b in curve:
        if e <= t:
            return b if t == prev_t else prev_b + (e - prev_t) / (t - prev_t) * (b - prev_b)
        prev_t, prev_b = t, b
    return curve[-1][1]


def pace_recovery(curve: list[tuple[float, float]], used: float, elapsed: float) -> tuple[float, float] | None:
    """The first stretch at or after `elapsed` where the budget stands above `used` — the window in which
    a window stuck at/over the pace line is free again, given that nothing else spends. Returned as
    (start, end) in elapsed%, or None when the budget never gets there at all, which is the honest answer
    for a flat or falling curve: only the reset frees that window.

        60:40, used 30, elapsed 20 → (45, 100)   (the budget passes 30% at 45% elapsed, and stays past it)
        60:40, used 30, elapsed 50 → (50, 100)   (already above: from the current instant)
        0:50,100:50, used 60, ...  → None        (a flat 50% budget never reaches 60% used)
        0:0,50:50,51:0, used 40    → (40, 50.2)  (a curve that gives budget back, briefly)

    `start` is the EQUALITY point, and equality is still a block (`under-pace` means strictly under), so a
    caller must wait until strictly inside (start, end) — a fixed delay past `start` would step over a
    short stretch entirely. See _pace_free_at."""
    e0 = max(0.0, min(100.0, elapsed))
    start = e0 if pace_budget(curve, e0) > used else None
    if start is None:
        prev_t, prev_b = curve[0]
        for t, b in curve:
            if t > e0 and b > used:
                # The first segment ending above `used`. The budget at e0 is at or below it, so this
                # segment rises through it; interpolate the crossing and never report a moment already
                # past. A segment that somehow does not rise cannot be solved, so take its end, where the
                # budget is above `used` by inspection.
                span, rise = t - prev_t, b - prev_b
                start = t if span <= 0 or rise <= 0 else max(prev_t + (used - prev_b) / rise * span, e0)
                break
            prev_t, prev_b = t, b
    if start is None:
        return None
    # Where it drops back: the first segment after `start` ENDING at or below `used`. That segment must
    # fall (it began above `used`, or `start` would be inside it), so the crossing solves the same way.
    prev_t, prev_b = curve[0]
    for t, b in curve:
        if t > start and b <= used:
            span, fall = t - prev_t, prev_b - b
            end = t if span <= 0 or fall <= 0 else prev_t + (prev_b - used) / fall * span
            return start, max(end, start)
        prev_t, prev_b = t, b
    return start, 100.0


def pace_zero_plateau(curve: list[tuple[float, float]]) -> float:
    """τ₀ = sup{t : the budget is 0 across the whole of [0, t]} — how long a fresh window stays
    completely unspendable under this curve. 0 means the budget is positive at (or immediately after)
    the start of a window.

        0:0,100:100     → 0    (budget rises the instant the window opens)
        0:10,100:100    → 0    (10% allowed immediately)
        0:0,90:0,100:95 → 90   (nothing may be spent until 90% of the window has elapsed)

    An idle window has no measured start. Preserve an explicit zero-spend
    startup interval without inventing a clock to override that policy."""
    plateau = 0.0
    for t, b in curve:
        if b != 0:
            break
        plateau = t
    return plateau


# How far past the crossing a pace-blocked window is worth waking for. pace_recovery reports the moment
# the budget REACHES current usage, and equality is still a block (`under-pace` is strict), so waking
# exactly there would find the window still held; the reset clock the elapsed% is derived from can also
# be a few seconds stale. This is the allowance for both. It delays the wake by up to three minutes,
# which is nothing against the multi-hour wait it replaces — but it is a clock-skew allowance, NOT a
# quota margin: the headroom it buys depends on the curve's local slope (on a weekly window it is a
# fraction of a budget point). What makes the wake worth taking is the forced re-read that follows it.
# _pace_free_at shortens it rather than overshooting a brief stretch of budget.
PACE_EASE_S = 180


def _idle_spend_block(curve: list[tuple[float, float]] | None = None) -> str | None:
    """Preserve deliberate zero-spend startup policy without inventing an idle clock."""
    tau0 = pace_zero_plateau(pace_curve() if curve is None else curve)
    if tau0 <= 0:
        return None
    return f"pace budget stays 0% through {tau0:g}% of the window"


# --- the raw epistemic state of one quota window -------------------------------------------------
# Read what the endpoint actually said about a window BEFORE any pacing, and keep WHY it is unusable.
# The four states are exhaustive and deliberately not collapsible into each other:
#
#   active     a finite usage% AND a valid, not-yet-elapsed reset clock. The ONLY state that paces.
#   idle       a RECOGNIZED post-reset representation: the window rolled and nothing has opened the
#              next cycle yet (Anthropic reports the window as null, or with an explicit null usage /
#              null reset, in the gap). Permits ordinary work if startup-spend policy allows it.
#   absent     the payload carries no record for this window at all (schema drift, a truncated body).
#   malformed  a record exists but is contradictory, non-finite, invalid, or unrecognized.
#
# `absent` and `malformed` FAIL CLOSED: an unreadable hard quota constraint is not the same thing as
# no constraint, so a window we cannot read must never be dropped from the gating set. Only `active`
# reaches the pacing curve.
STATE_ACTIVE = "active"

STATE_IDLE = "idle"

STATE_ABSENT = "absent"

STATE_MALFORMED = "malformed"

# --- pacing statuses ------------------------------------------------------------------------------
# `under-pace` means POSITIVE HEADROOM — strictly under the budget — and nothing else. It is the only
# status that may start a new request. Sitting exactly ON the budget is its own status: a request costs
# something, so used == budget has no room for it, and collapsing the two let a 0% budget authorize
# spending at 0% used (every window at elapsed 0 under the default curve).
STATUS_UNDER_PACE = "under-pace"

STATUS_AT_BUDGET = "at-budget"

STATUS_OVER_PACE = "over-pace"

STATUS_EXHAUSTED = "exhausted"

# Soft = real quota remains and only the burn-pace throttle is holding us; this is what --ignore-quota
# may override. Hard = fail-closed: exhausted, or a window we cannot read / cannot legitimately spend
# against. `unknown` is the generic fail-closed status the codex reader still emits.
SOFT_STATUSES = (STATUS_AT_BUDGET, STATUS_OVER_PACE)

HARD_STATUSES = (STATUS_EXHAUSTED, "idle-blocked", STATE_ABSENT, STATE_MALFORMED, "unknown")

# How a single JSON field read: omitted, explicitly null, a usable value, or garbage. Collapsing these
# is what let an invalid reset timestamp read the same as an explicit null (⇒ "fresh window").
_F_MISSING, _F_NULL, _F_VALUE, _F_BAD = "missing", "null", "value", "bad"

_ABSENT_REC = object()  # sentinel: this representation has no record for the window at all

_FLAT_KEY = {"session": "five_hour", "weekly": "seven_day"}

_WINDOW_S = {"session": SESSION_WINDOW_S, "weekly": WEEK_WINDOW_S}


@dataclass
class Reading:
    """One Claude quota window as the endpoint reported it, before pacing. `used`/`resets_at` are only
    meaningful when state is `active`; `detail` names the offending condition for the other states and
    `source` says which representation it came from (`limits` or the flat key)."""

    window: str  # session | weekly
    state: str  # active | idle | absent | malformed
    used: float | None = None  # percent 0..100
    resets_at: float | None = None  # epoch seconds
    detail: str | None = None
    source: str | None = None


@dataclass
class Window:
    name: str
    used: float | None  # percent 0..100 (None = unknown)
    elapsed: float | None  # percent 0..100 (None = unknown)
    resets_at: float | None  # epoch seconds
    status: str  # under-pace | over-pace | exhausted | idle | idle-blocked | absent | malformed | unknown
    budget: float | None = None  # pace budget (max allowed used%) at this window's elapsed%, if computed
    detail: str | None = None  # why a non-pacing status happened, phrased to follow the window name


@dataclass
class Provider:
    name: str  # codex | claude
    available: bool  # every actual constraint permits work (and a usable model)
    model: str | None  # gpt-5 | opus | None
    windows: list[Window] = field(default_factory=list)
    error: str | None = None
    next_eligible: float | None = None  # epoch when a blocking window should free (a pace-blocked one
    # against the curve, an exhausted one at its reset); see Quota._next_eligible
    retry_after: float | None = None  # seconds the endpoint asked us to back off (HTTP 429); NOT a
    # quota reset — must not be classified as exhausted/next_eligible
    # The usage endpoint answered HTTP 429 (or we are still in the cooldown one started). Set whether the
    # verdict came from a cached reading or not, so the latest fetch's outcome is never lost to the cache.
    rate_limited: bool = False
    # A transient telemetry failure, not evidence that the model cannot serve work.
    # Only --ignore-quota may proceed without a usable reading.
    telemetry_unavailable: bool = False
    model_refusal: bool = False  # actual model refusal; bounded retry independent of usage polling
    credential_scope: str | None = None  # optional usage-login inspection or work-phase route


def _finite_num(x: object) -> bool:
    """A usable numeric percentage: a real int/float that isn't a bool and isn't NaN/inf. The usage
    endpoints are reverse-engineered JSON (whose decoder even accepts NaN/Infinity), so anything else is
    treated as missing telemetry — fail-closed — rather than clamped into a spurious value."""
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _classify_window(
    name: str,
    used: float | None,
    elapsed: float | None,
    resets_at: float | None,
    limit_reached: bool,
    provider: str | None = None,
) -> Window:
    # Fail CLOSED on missing OR garbage data. These endpoints are reverse-engineered: a schema drift that
    # drops `used`/the reset clock, or hands us a non-number / NaN / inf, must read as 'unknown' (⇒
    # provider unavailable), NEVER as fresh / under-pace, so it can't silently unlock spending. A hard
    # limit_reached still exhausts regardless of the elapsed value. Clamp valid percentages to [0,100].
    e = max(0.0, min(100.0, elapsed)) if _finite_num(elapsed) else None
    if limit_reached:
        return Window(name, used, e, resets_at, STATUS_EXHAUSTED)
    if not _finite_num(used) or e is None:
        return Window(name, used, e, resets_at, "unknown")
    u = max(0.0, min(100.0, used))
    thr = pace_budget(pace_curve(provider), e)  # max allowed used% at this elapsed%, per the operator's curve
    # Strictly under the budget = headroom for another request. Exactly AT it is not: the next request
    # costs something, so starting one would put us over. (Equality is not an edge case — the default
    # curve's budget is 0 at elapsed 0, so a fresh window sits exactly on its budget.)
    if u >= 100:
        st = STATUS_EXHAUSTED
    elif u < thr:
        st = STATUS_UNDER_PACE
    elif u == thr:
        st = STATUS_AT_BUDGET
    else:
        st = STATUS_OVER_PACE
    return Window(name, used, e, resets_at, st, thr)


def _pace_free_at(window: Window, now: float, provider: str | None = None) -> float | None:
    """When a window held by the PACE line should have budget again, as an epoch — or None when nothing
    but the reset will free it (a flat or falling curve, or a window we cannot measure).

    Elapsed% converts back to wall clock at the rate the window's own reset clock implies, so a codex
    window of whatever length its payload reports reads the same way as a Claude one."""
    if window.used is None or window.elapsed is None or window.resets_at is None:
        return None
    left, remaining = window.resets_at - now, 100.0 - window.elapsed
    if left <= 0 or remaining <= 0:  # rolling over right now; the reset is the answer
        return None
    free = pace_recovery(pace_curve(provider), window.used, window.elapsed)
    if free is None:
        return None
    start, end = free
    per_pct = left / remaining  # seconds of wall clock per elapsed%
    # Ease past the equality, but stay INSIDE the stretch that has budget: a curve may hand back only a
    # brief one, and a fixed three minutes would step over it and wait for the reset instead.
    ease = min(PACE_EASE_S, (end - start) * per_pct / 2)
    # That bound also keeps the answer inside the window: the stretch ends at 100% elapsed at the latest,
    # so easing to its midpoint cannot reach the reset. The min() is belt and braces.
    return min(now + (start - window.elapsed) * per_pct + ease, window.resets_at)


def _parse_iso(s: object) -> float | None:
    """An ISO-8601 timestamp as epoch seconds, or None when it is not one. Callers must NOT read None
    as "no timestamp" — see _reset_kind, which keeps 'absent', 'explicitly null' and 'unparseable'
    apart, because a null reset clock is a reset window and garbage is telemetry we cannot read."""
    if not isinstance(s, str) or not s:
        return None
    try:
        from datetime import datetime

        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        return None


# --- Claude usage records: parse ONE window, from ONE representation ------------------------------
def _field(rec: dict, *names: str) -> tuple[bool, object]:
    """(present, raw) for the first of `names` the record actually carries. An OMITTED field and one
    explicitly set to null are different statements and must stay distinguishable."""
    for n in names:
        if n in rec:
            return True, rec[n]
    return False, None


def _usage_kind(rec: dict) -> tuple[str, float | None]:
    """Classify a record's usage percentage: missing / explicitly null / a usable value / garbage.
    Non-numeric, boolean, NaN/inf and negative values are `bad` — never silently a zero, which is the
    single most permissive reading there is."""
    present, raw = _field(rec, "percent", "utilization")
    if not present:
        return _F_MISSING, None
    if raw is None:
        return _F_NULL, None
    if not _finite_num(raw) or raw < 0:
        return _F_BAD, None
    return _F_VALUE, float(raw)


def _reset_kind(rec: dict) -> tuple[str, float | None]:
    """Classify a record's reset clock: missing / explicitly null / a parsed epoch / invalid. An
    unparseable or wrongly-typed timestamp must not collapse into the same value as an explicit null:
    null is the endpoint saying "no window open" (idle), garbage is a clock we cannot read (malformed
    ⇒ fail closed). Both used to parse to None and read as a fresh window."""
    present, raw = _field(rec, "resets_at")
    if not present:
        return _F_MISSING, None
    if raw is None:
        return _F_NULL, None
    ts = _parse_iso(raw)
    return (_F_VALUE, ts) if ts is not None else (_F_BAD, None)


def _claude_record_state(rec: dict, now: float, window_s: float) -> tuple[str, str | None, float | None, float | None]:
    """(state, detail, used, resets_at) for one PRESENT window record, over the two 4-valued fields:

        usage \\ reset | value              | null    | missing   | invalid
        --------------+--------------------+---------+-----------+----------
        value         | active (or idle if | 0: idle | 0: idle   | malformed
                      | the clock elapsed) | >0: mal | >0: mal   |
        null          | malformed          | idle    | idle      | malformed
        missing       | malformed          | idle    | malformed | malformed
        invalid       | malformed          | malform | malformed | malformed

    The shape of the table is one rule: `idle` needs an EXPLICIT statement that the window is not open
    (a null field, or a zero usage with no clock) and nothing contradicting it. A record that simply
    says nothing at all (both fields omitted) is unrecognized, not idle — schema drift must not be able
    to delete a hard quota constraint by dropping fields. A usage figure with no clock (>0%) and a live
    clock with no usage figure are both contradictions: real spend we cannot pace against."""
    uk, used = _usage_kind(rec)
    rk, resets = _reset_kind(rec)
    if uk == _F_BAD:
        return STATE_MALFORMED, "usage figure is not a usable percentage", None, resets
    if rk == _F_BAD:
        return STATE_MALFORMED, "reset timestamp invalid", used, None
    if rk == _F_VALUE:
        if uk != _F_VALUE:
            why = "usage figure missing" if uk == _F_MISSING else "usage figure reported as null"
            return STATE_MALFORMED, f"{why} with a live reset clock", None, resets
        if resets < now - CLAUDE_RESET_SKEW_S:
            # The clock itself says this window already ended; its usage% describes the PREVIOUS cycle,
            # so pacing on it would be wrong in both directions. Treat it as the post-reset gap.
            return STATE_IDLE, "reset clock already elapsed", used, resets
        if resets - now > window_s + CLAUDE_RESET_SKEW_S:
            # A clock further out than the window is long cannot describe this window. Parsing is not
            # validation: a sentinel far-future timestamp would otherwise clamp elapsed to 0 and pace as
            # if the window had just opened, on a number we know is wrong. Fail closed instead.
            return STATE_MALFORMED, f"reset timestamp implausible ({_hours(resets - now)} away)", None, None
        return STATE_ACTIVE, None, used, resets
    # No reset clock stated at all (explicitly null, or omitted).
    if uk == _F_VALUE:
        if used > 0:
            return STATE_MALFORMED, f"usage {used:g}% reported with no reset clock", used, None
        return STATE_IDLE, None, used, None
    if _F_NULL in (uk, rk):
        return STATE_IDLE, None, None, None
    return STATE_MALFORMED, "record carries neither a usage figure nor a reset clock", None, None


def _hours(seconds: float) -> str:
    """A reset distance, phrased for an operator: hours under a day, else days."""
    return f"{seconds / 3600:.0f}h" if abs(seconds) < 48 * 3600 else f"{seconds / 86400:.0f}d"


def _claude_reading(window: str, source: str, rec: object, now: float) -> Reading:
    """One window, read out of ONE representation. The record itself has three shapes before its
    fields matter: missing entirely (absent — fail closed), an explicit JSON null (a positive "this
    window is not open" ⇒ idle), or a value that had better be an object."""
    if rec is _ABSENT_REC:
        return Reading(window, STATE_ABSENT, detail="limit missing from usage response", source=source)
    if rec is None:
        return Reading(window, STATE_IDLE, source=source)
    if not isinstance(rec, dict):
        return Reading(window, STATE_MALFORMED, detail=f"record is not an object ({source})", source=source)
    state, detail, used, resets = _claude_record_state(rec, now, _WINDOW_S[window])
    if detail and state == STATE_MALFORMED:
        detail = f"{detail} ({source})"
    return Reading(window, state, used, resets, detail, source)


def _claude_limits_record(payload: dict, window: str) -> object:
    """This window's entry in the structured `limits` array, or _ABSENT_REC. Each entry carries a
    `group`/`kind` (session | weekly_all | weekly_scoped), a `percent`, a `resets_at` and a `scope`
    that is non-null for the per-model weekly caps (which don't gate the worker's opus, so they are
    skipped). Looked up PER WINDOW: an array that carries only the weekly must not cost us the weekly
    just because the session entry is missing."""
    limits = payload.get("limits")
    if not isinstance(limits, list):
        return _ABSENT_REC
    for lim in limits:
        if not isinstance(lim, dict):
            continue
        group = str(lim.get("group") or lim.get("kind") or "")
        if window == "session" and group == "session":
            return lim
        if window == "weekly" and group.startswith("weekly") and not lim.get("scope"):
            return lim  # the unscoped overall weekly (weekly_all); model-scoped caps are skipped
    return _ABSENT_REC


def _claude_flat_record(payload: dict, window: str) -> object:
    """This window's legacy flat record (`five_hour` / `seven_day`), or _ABSENT_REC when the key is not
    in the payload at all. A key present with a null value is NOT absent — it is a record."""
    key = _FLAT_KEY[window]
    return payload[key] if key in payload else _ABSENT_REC


def _claude_window_reading(payload: dict, window: str, now: float | None = None) -> Reading:
    """The reading for ONE window, judged independently of the other.

    SOURCE PRECEDENCE — the structured `limits` array is AUTHORITATIVE per window: if it carries a
    record for this window, that record decides the state, including idle and malformed, and the legacy
    flat key is not consulted. Only when `limits` has no record for this window (or is absent / not a
    list) do we fall back to the flat key.

    Letting a healthy-looking flat record outvote a present-but-broken `limits` record would be exactly
    the failure this whole model exists to prevent: the newer representation is what the provider is
    actually reporting, and "the legacy field still looks fine" is not evidence that a malformed current
    record is safe to ignore. The two windows resolve their source separately: the session's record
    being absent from `limits` says nothing about the weekly's."""
    now = time.time() if now is None else now
    rec = _claude_limits_record(payload, window)
    if rec is not _ABSENT_REC:
        return _claude_reading(window, "limits", rec, now)
    return _claude_reading(window, _FLAT_KEY[window], _claude_flat_record(payload, window), now)


def _claude_payload_problem(payload: object) -> str | None:
    """None when this is a usage response we can even begin to read — a JSON object — else why not.
    A truthy list/string/number is not an object: reading it would raise, and an exception in the pacer
    is not a quota verdict. Applied to fresh responses AND to anything we load from cache."""
    if isinstance(payload, dict):
        return None
    return f"claude usage response is not a JSON object (got {type(payload).__name__})"


def _claude_unauthorized(prov: Provider) -> bool:
    """Whether this verdict is the usage endpoint refusing our credential, as opposed to any of the
    other ways a read fails. Only this one is worth answering with a credential rotation."""
    return bool(prov.error and prov.error.startswith("claude usage HTTP 401"))


def _claude_readings(payload: dict, now: float | None = None) -> list[Reading]:
    """The session and the overall (unscoped) weekly, each read on its own. These two gate the
    worker's opus; the per-model weekly caps do not."""
    now = time.time() if now is None else now
    if not isinstance(payload, dict):  # never .get() on a non-object; callers treat both as hard blocks
        payload = {}
    return [_claude_window_reading(payload, w, now) for w in ("session", "weekly")]


# How long a Claude agent's stream reuses one look at the paced credential before checking again for a
# renewed token. A macOS Keychain read is a subprocess, too costly for every rate_limit_event.
CLAUDE_STREAM_CREDS_RECHECK_S = 60


def _claude_stream_payload(windows: object, observed_at: float) -> dict | None:
    """Claude Code's `rate_limit_info.unifiedWindows`, rewritten in the usage endpoint's flat shape
    (`five_hour` / `seven_day`, each `{utilization: percent, resets_at: ISO-8601}`), or None when it
    does not describe BOTH windows that gate the worker with a usable figure and a live clock.

    The stream states utilization as a 0-1 fraction and the reset as unix seconds, both copied from the
    model response's rate-limit headers; the endpoint states a percentage and an ISO timestamp. A
    window missing or unreadable here is not evidence that it is idle, so it rejects the whole reading.
    So does a reset clock at or before `observed_at`: the endpoint classifier reads an elapsed clock as
    the idle gap after a reset, which is right for a live endpoint answer but not for an event that may
    describe a window that has since ended. A figure that is already a percentage would read 100 times
    too high, which blocks rather than permits."""
    if not isinstance(windows, dict) or not _finite_num(observed_at):
        return None
    from datetime import UTC, datetime

    payload = {}
    for key in ("five_hour", "seven_day"):
        window = windows.get(key)
        if not isinstance(window, dict):
            return None
        used, resets = window.get("utilization"), window.get("resetsAt")
        if not _finite_num(used) or used < 0 or not _finite_num(resets) or resets <= observed_at:
            return None
        try:
            resets_at = datetime.fromtimestamp(resets, UTC).isoformat()
        except (ValueError, OverflowError, OSError):
            return None
        payload[key] = {"utilization": used * 100, "resets_at": resets_at}
    return payload


def _claude_access_token(path: object) -> str | None:
    """The access token in a Claude credential file, or None. Never raises."""
    try:
        token = _as_dict(_as_dict(_read_json_file(Path(path))).get("claudeAiOauth")).get("accessToken")
    except (TypeError, ValueError, OSError):
        return None
    return token if isinstance(token, str) and token else None


def _readings_valid_until(readings: list[Reading], observed_at: float, ttl: float) -> float | None:
    """Share well-formed active/idle observations until TTL or an original active reset."""
    if any(r.state not in (STATE_ACTIVE, STATE_IDLE) for r in readings):
        return None
    return min(
        [
            observed_at + ttl,
            *[r.resets_at for r in readings if r.state == STATE_ACTIVE and r.resets_at is not None],
        ]
    )


def _claude_valid_until(readings: list[Reading], observed_at: float) -> float | None:
    """Share well-formed active/idle observations until TTL or an original active reset.

    Classify at the fetch time, including on cache reads: an old active window
    must never become a fresh idle observation just because its reset passed.
    """
    return _readings_valid_until(readings, observed_at, QUOTA_TTL["claude"])


def _agy_quota_group(model: str | None) -> str:
    """Select the Antigravity quota group covering `model`."""
    m = (model or AUTHORING_DEFAULTS["agy"][0]).strip().lower()
    return "Claude and GPT models" if m.startswith(("claude-", "gpt-")) else "Gemini Models"


def _agy_bucket_reading(window: str, bucket: object, now: float) -> Reading:
    source = "command.data.groups"
    if bucket is _ABSENT_REC:
        return Reading(window, STATE_ABSENT, detail="limit missing from agy usage response", source=source)
    if not isinstance(bucket, dict):
        return Reading(window, STATE_MALFORMED, detail=f"bucket is not an object ({source})", source=source)
    norm: dict[str, object] = {}
    if "remaining_fraction" in bucket:
        rem = bucket["remaining_fraction"]
        if rem is None:
            norm["percent"] = None
        elif not _finite_num(rem) or rem < 0 or rem > 1:
            return Reading(window, STATE_MALFORMED, detail=f"remaining_fraction out of range ({source})", source=source)
        else:
            norm["percent"] = round((1.0 - float(rem)) * 100.0, 6)
    if "reset_time" in bucket:
        norm["resets_at"] = bucket["reset_time"]
    window_s = _WINDOW_S[window]
    state, detail, used, resets = _claude_record_state(norm, now, window_s)
    if state == STATE_ACTIVE and used == 0 and resets is not None and resets >= now + window_s - CLAUDE_RESET_SKEW_S:
        # Antigravity keeps an unopened 100%-remaining window's reset_time sliding at
        # ~now + window_s instead of returning null. Under default 60:40 pacing (0% budget at 0%
        # elapsed), pacing it as active holds the window at `at-budget` (`used 0% = 0%`) forever.
        # Treat a full bucket whose reset is still a full window away as idle so startup-spend
        # policy governs first use cleanly (permitting 60:40, still blocking explicit zero plateaus).
        return Reading(window, STATE_IDLE, used, None, None, source)
    if detail and state == STATE_MALFORMED:
        detail = f"{detail} ({source})"
    return Reading(window, state, used, resets, detail, source)


def _agy_readings(payload: object, group_name: str, now: float | None = None) -> list[Reading]:
    """Read session (`5h`) and weekly (`weekly`) quota buckets for `group_name` from `agy -p /usage`."""
    now = time.time() if now is None else now
    source = "command.data.groups"
    if not isinstance(payload, dict):
        return [
            Reading(w, STATE_MALFORMED, detail=f"agy usage response is not an object ({source})", source=source)
            for w in ("session", "weekly")
        ]
    cmd = payload.get("command")
    data = cmd.get("data") if isinstance(cmd, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return [
            Reading(w, STATE_ABSENT, detail="groups missing from agy usage response", source=source)
            for w in ("session", "weekly")
        ]
    group = next((g for g in groups if isinstance(g, dict) and g.get("name") == group_name), None)
    if group is None:
        return [
            Reading(w, STATE_ABSENT, detail=f"{group_name} group missing from agy usage response", source=source)
            for w in ("session", "weekly")
        ]
    buckets = group.get("buckets")
    if not isinstance(buckets, list):
        return [
            Reading(w, STATE_MALFORMED, detail=f"buckets is not a list ({source})", source=source)
            for w in ("session", "weekly")
        ]
    by_window: dict[str, object] = {}
    for bucket in buckets:
        if not isinstance(bucket, dict):
            continue
        win = {"5h": "session", "weekly": "weekly"}.get(str(bucket.get("window") or ""))
        if win and win not in by_window:
            by_window[win] = bucket
    return [_agy_bucket_reading(w, by_window.get(w, _ABSENT_REC), now) for w in ("session", "weekly")]


def _agy_valid_until(readings: list[Reading], observed_at: float) -> float | None:
    return _readings_valid_until(readings, observed_at, QUOTA_TTL["agy"])


def _codex_clocks(w: object) -> tuple[float, float] | None:
    """(window_length, seconds_remaining) for one codex window, or None when what it reports cannot be a
    clock we may pace against.

    Both numbers must be real and finite (`isinstance(x, int)` alone would accept `true`, which JSON
    allows and which would sail through the arithmetic below as 1), and the remainder must lie in
    (0, limit]. `ra == limit` is a window that just opened, which the endpoint does report. `ra == 0` is
    NOT a live window: it says this one is rolling over as we read it, and it computes to 100% elapsed,
    where the budget is the whole quota — so every usage figure short of 100 would read as `under-pace`
    on a window a request would no longer land in. A window failing this reads as `unknown`, which is
    fail-closed, rather than as an elapsed fraction computed from a clock we cannot place."""
    if not isinstance(w, dict):
        return None
    lim, ra = w.get("limit_window_seconds"), w.get("reset_after_seconds")
    if not _finite_num(lim) or not _finite_num(ra) or lim <= 0 or not 0 < ra <= lim:
        return None
    return float(lim), float(ra)


def _codex_valid_until(payload: dict, observed_at: float) -> float | None:
    """The same rule for codex, read off the raw payload: the earliest reset among the windows it
    reports, or None when any present window does not say when it rolls.

    Codex states a window as `reset_after_seconds` REMAINING rather than an absolute clock, which is
    exactly why the entry needs an expiry: nothing in the payload itself goes stale, so without this a
    cached response would keep describing a live window long after that window had rolled, pacing the new
    one against the old one's usage."""
    rl = payload.get("rate_limit")
    if not isinstance(rl, dict):
        return None
    resets = []
    for key in ("primary_window", "secondary_window"):
        w = rl.get(key)
        if w is None:  # not applicable to this account — see _codex_from_payload
            continue
        clocks = _codex_clocks(w)
        if clocks is None:
            return None  # a window we cannot place in time; do not pin the payload at all
        resets.append(observed_at + clocks[1])
    return min(resets) if resets else None


def _window_from_reading(r: Reading, now: float | None = None, provider: str = "claude") -> Window:
    """Pace active data at its observation time; idle supplies no invented clock."""
    if r.state == STATE_ACTIVE:
        window_s = _WINDOW_S[r.window]
        elapsed = (window_s - (r.resets_at - (time.time() if now is None else now))) / window_s * 100
        return _classify_window(r.window, r.used, elapsed, r.resets_at, False, provider)
    if r.state == STATE_IDLE:
        blocked = _idle_spend_block(pace_curve(provider))
        return Window(
            r.window,
            None,
            None,
            None,
            "idle-blocked" if blocked else STATE_IDLE,
            detail=blocked or "no active window reported",
        )
    return Window(r.window, r.used, None, r.resets_at, r.state, detail=r.detail)


class UsageTransportError(GitHubError):
    """The usage service could not be reached; no quota or authentication verdict."""


@dataclass
class _UsageResponse:
    code: int
    payload: dict
    retry_after: float | None
    retry_after_raw: str | None = None
    request_id: str | None = None

    def __iter__(self):
        # Preserve the three-value interface used by quota readers and endpoint fixtures.
        return iter((self.code, self.payload, self.retry_after))


def _usage_retry_after(raw: str | None) -> float | None:
    """Unlike GitHub's retry policy, do not shorten a usage server's requested pause."""
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        try:
            seconds = parsedate_to_datetime(raw).timestamp() - time.time()
        except (TypeError, ValueError, OverflowError):
            return None
    return max(0.0, seconds) if math.isfinite(seconds) and seconds <= USAGE_RETRY_AFTER_SANITY_S else None


def _usage_response(code: int, payload: dict, headers) -> _UsageResponse:
    raw = headers.get("Retry-After")
    request_id = headers.get("request-id") or headers.get("x-request-id")
    return _UsageResponse(
        code, payload, _usage_retry_after(raw), (raw or "")[:256] or None, (request_id or "")[:256] or None
    )


def _http_get_json(url: str, headers: dict, timeout: int = 15) -> _UsageResponse:
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return _usage_response(r.status, json.loads(r.read().decode()), r.headers)
    except urllib.error.HTTPError as e:
        return _usage_response(e.code, {}, e.headers)
    except (urllib.error.URLError, TimeoutError, OSError, HTTPException) as e:
        raise UsageTransportError(f"usage fetch failed: {e}") from e
    except (json.JSONDecodeError, UnicodeError) as e:
        raise GitHubError("usage response is not valid JSON") from e


def _read_json_file(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError, UnicodeError):
        return None


def _cooldown_left(record: object) -> tuple[float, int | None]:
    """(seconds left, the HTTP status that started it) for one usage-endpoint cooldown record, or
    (0, None) for an expired, absent or corrupt one."""
    if not isinstance(record, dict):
        return 0.0, None
    until, wait, code = record.get("until"), record.get("wait"), record.get("code")
    if not (_finite_num(until) and _finite_num(wait) and 0 < wait <= USAGE_RETRY_AFTER_SANITY_S):
        return 0.0, None  # corrupt: never let it park us
    if not isinstance(code, int) or isinstance(code, bool) or code == 401 or not (code == 0 or 100 <= code <= 599):
        return 0.0, None
    # A wall clock stepped backwards makes the remainder look longer than the wait itself; that is still
    # a cooldown, just one we can only bound by its own length.
    left = min(until - time.time(), wait)
    return (left, code if isinstance(code, int) else None) if left > 0 else (0.0, None)


def _outlasts(record: object, until: float) -> bool:
    """Whether a live cooldown record already runs to `until` or beyond. Deadline against deadline, so
    the answer does not depend on how long the caller took to get here."""
    return time.time() + _cooldown_left(record)[0] >= until


def _safe_exists(path: Path) -> bool:
    """Path.exists() that never raises. A permission-denied probe (EPERM/EACCES — e.g. a sandbox or
    macOS data protection that walls off ~/.codex or ~/.claude) degrades to False instead of crashing,
    matching how _read_json_file swallows OSError. Use it to probe credential/config paths under the
    operator's home, whose permissions we don't control."""
    try:
        return path.exists()
    except OSError:
        return False


def _claude_keychain_attempts() -> list[list[str]]:
    """The `security` reads that locate Claude Code's Keychain item: service "Claude Code-credentials"
    keyed by the login user, then a service-only fallback for older CLI builds that stored it without an
    account (https://github.com/anthropics/claude-code/issues/9403)."""
    service = "Claude Code-credentials"
    user = os.environ.get("USER") or ""
    attempts = []
    if user:
        attempts.append(["security", "find-generic-password", "-s", service, "-a", user, "-w"])
    attempts.append(["security", "find-generic-password", "-s", service, "-w"])
    return attempts


def _claude_keychain_creds() -> dict | None:
    """macOS only: read Claude Code's OAuth blob from the login Keychain, where the CLI keeps creds
    instead of <config>/.credentials.json. Returns the same {"claudeAiOauth": {…}} dict as the file,
    or None when absent / locked / malformed.

    READ-ONLY on purpose — never writes the Keychain. The Keychain is one per-login-user store shared
    with the operator's interactive claude, and its single-use OAuth refresh token rotates on refresh.
    If the pacer refreshed and wrote it back, it would rotate the token out from under the operator's
    claude and log it out. So on token expiry the pacer just reports Claude unavailable for the cycle;
    the spawned claude refreshes the Keychain on its own runs.

    The item's service name is "Claude Code-credentials" with the login user as the account; older CLI
    builds stored it without an account, so fall back to a service-only search
    (https://github.com/anthropics/claude-code/issues/9403)."""
    for cmd in _claude_keychain_attempts():
        try:
            # Bound the read: an unattended GUI ACL prompt would otherwise block the pacer indefinitely
            # (headless/SSH returns 36 right away instead). On timeout, treat Claude as unavailable.
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        except OSError:
            return None
        except subprocess.TimeoutExpired:
            log(
                "claude creds: reading the login Keychain timed out (a Keychain access prompt may be "
                "waiting unanswered); grant access once, or run `security unlock-keychain`. Treating "
                "Claude as unavailable."
            )
            return None
        if p.returncode == 0:
            try:
                return json.loads(p.stdout.strip())
            except json.JSONDecodeError:
                return None
        if p.returncode == 36:  # errSecInteractionNotAllowed — Keychain locked (typical under SSH/headless)
            log(
                "claude creds: the login Keychain is locked (errSecInteractionNotAllowed); run "
                "`security unlock-keychain` to let the pacer read them. Treating Claude as unavailable."
            )
            return None
        # else (e.g. 44 = errSecItemNotFound for this service/account) → try the next attempt
    return None


def _claude_keychain_creds_interactive() -> dict | None:
    """macOS only: read the Claude OAuth blob from the login Keychain, INTERACTIVELY. Unlike the pacer's
    read this allows the GUI access prompt (long timeout, not 15s) and, if the Keychain is locked
    (errSecInteractionNotAllowed), runs `security unlock-keychain` once (it prompts for the login
    password on the terminal) and retries. Used to seed the bubble, where the in-container claude can't
    reach the host Keychain and needs a .credentials.json to be staged for it. Returns the
    {"claudeAiOauth": {…}} dict or None."""
    for unlocked in (False, True):
        locked = False
        for cmd in _claude_keychain_attempts():
            try:
                p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            except (OSError, subprocess.TimeoutExpired):
                return None
            if p.returncode == 0:
                try:
                    return json.loads(p.stdout.strip())
                except json.JSONDecodeError:
                    return None
            if p.returncode == 36:  # errSecInteractionNotAllowed (Keychain locked)
                locked = True
        if locked and not unlocked:
            log("claude creds: the login Keychain is locked; unlocking it (enter your login password if prompted)…")
            try:
                subprocess.run(["security", "unlock-keychain"], timeout=120)  # interactive (inherits tty)
            except (OSError, subprocess.TimeoutExpired):
                return None
            continue
        return None
    return None


def codex_dir(home: Path) -> Path:
    """Where Codex keeps its config + credentials. $CODEX_HOME wins (the same var codex itself honors);
    else the conventional <home>/.codex. Isolation repoints $CODEX_HOME at the per-worker copy, and on
    macOS that redirect IS the isolation: $HOME stays at the operator's so the login Keychain remains
    reachable, so <home>/.codex would otherwise resolve to the operator's own credential."""
    d = os.environ.get("CODEX_HOME")
    return Path(d) if d else home / ".codex"


def claude_dir(home: Path) -> Path:
    """Where Claude Code keeps its config + credentials. $CLAUDE_CONFIG_DIR wins (the same var Claude
    Code itself honors for a non-default config location, e.g. switching personal/work accounts); else
    the conventional <home>/.claude. Isolation repoints $CLAUDE_CONFIG_DIR at the per-worker copy."""
    d = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(d) if d else home / ".claude"


def normalize_claude_usage_credentials() -> Path | None:
    """Pin the usage file in the operator context before a worker moves HOME, including old loops."""
    raw = os.environ.get("TAUCETI_CLAUDE_USAGE_CREDENTIALS", "").strip()
    if not raw:
        return None
    from .paths import login_home

    home = os.environ.get("HOME", str(login_home()))
    if os.environ.get("TAUCETI_DATA_HOME") == home:
        anchor = os.environ.get("TAUCETI_CLAUDE_USAGE_OPERATOR_HOME") or str(login_home())
    else:
        anchor = home
    os.environ["TAUCETI_CLAUDE_USAGE_OPERATOR_HOME"] = anchor
    configured = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if configured:
        agent_dir = (
            Path(anchor) / configured.removeprefix("~").lstrip("/")
            if configured == "~" or configured.startswith("~/")
            else Path(configured).expanduser()
        )
        agent_dir = Path(os.path.abspath(agent_dir))
        try:
            agent_dir = agent_dir.resolve()
        except (OSError, RuntimeError):
            pass
        os.environ["CLAUDE_CONFIG_DIR"] = str(agent_dir)
    if raw == "~" or raw.startswith("~/"):
        path = Path(anchor) / raw.removeprefix("~").lstrip("/")
    else:
        path = Path(raw).expanduser()
    path = Path(os.path.abspath(path))
    try:
        if path.is_dir():
            path /= ".credentials.json"
    except OSError:
        pass
    try:
        path = path.resolve()
    except (OSError, RuntimeError):
        pass  # Configuration validation below refuses an unresolvable alias before use.
    os.environ["TAUCETI_CLAUDE_USAGE_CREDENTIALS"] = str(path)
    return path


def claude_usage_credentials() -> Path | None:
    """Optional normalized usage-only login file, independent of the credential agents receive."""
    return normalize_claude_usage_credentials()


def claude_agent_credential_route(phases: list[str], *, bubble: bool) -> str:
    """Strictest actual credential route among the worker's selected agent phases."""
    selected = phases or ALLOWED_TASKS
    if "security-audit" in selected:
        return "access-only"
    if "review" in selected or (bubble and any(SANDBOX_DEFAULT.get(phase, False) for phase in selected)):
        return "file"
    return "environment"


def claude_agent_credentials(cfg) -> tuple[Path, ...]:
    """Agent-facing file and its renewable source, never the separate usage login."""
    directory = claude_dir(cfg.home)
    paths = [directory / ".credentials.json"]
    source = _read_marker(directory / ".tauceti-creds-source")
    if source:
        paths.append(Path(source).expanduser() / ".credentials.json")
    return tuple(dict.fromkeys(paths))


def claude_agent_file_route_supported() -> bool:
    """Whether separate-usage agent file routes are implemented on this platform."""
    return sys.platform != "darwin"  # macOS file selection is implemented separately in #682.


def claude_file_credential_problem(path: Path, *, renewable: bool) -> str | None:
    """Validate a file handed to an agent; copies must already hold a live access token."""
    oauth = _as_dict(_as_dict(_read_json_file(path)).get("claudeAiOauth"))
    if not isinstance(oauth.get("accessToken"), str) or not oauth["accessToken"].strip():
        return f"no {path} (the credential agents launch from)"
    expires = oauth.get("expiresAt")
    if "expiresAt" in oauth and not _finite_num(expires):
        return f"invalid expiry in {path} (the credential agents launch from)"
    can_renew = renewable and isinstance(oauth.get("refreshToken"), str) and bool(oauth["refreshToken"].strip())
    if not can_renew and expires is not None and expires <= time.time() * 1000:
        return (
            f"the token agents launch from in {path} has expired; renew that login or replace it with a "
            "new `claude setup-token`"
        )
    return None


def _same_credential_file(first: Path, second: Path) -> bool:
    if first.resolve() == second.resolve():
        return True
    try:
        return first.samefile(second)
    except OSError:
        return False


def _claude_identity(oauth: dict) -> dict[str, set[str]]:
    account = _as_dict(oauth.get("account"))
    values = {
        "account": [oauth.get(k) for k in ("accountUuid", "account_uuid", "accountId")]
        + [account.get(k) for k in ("uuid", "id")],
        "email": [oauth.get("emailAddress"), account.get("email_address")],
    }
    return {
        kind: {v.strip().casefold() for v in items if isinstance(v, str) and v.strip()}
        for kind, items in values.items()
    }


def claude_usage_identity_verified(cfg) -> bool:
    """Whether available local account fields corroborate the two credentials; never probes a provider."""
    usage = claude_usage_credentials()
    if usage is None or sys.platform == "darwin":
        return False
    measured = _as_dict(_as_dict(_read_json_file(usage)).get("claudeAiOauth"))
    agent = _as_dict(_as_dict(_read_json_file(claude_agent_credentials(cfg)[0])).get("claudeAiOauth"))
    route = os.environ.get("TAUCETI_CLAUDE_AGENT_CREDENTIAL", "environment")
    environment_token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip()
    if route == "environment" and environment_token and environment_token != agent.get("accessToken"):
        return False
    first, second = _claude_identity(measured), _claude_identity(agent)
    if any(first[kind] and second[kind] and first[kind].isdisjoint(second[kind]) for kind in first):
        return False
    return any(first[kind] & second[kind] for kind in first)


def claude_usage_configuration_problem(cfg, *, check_identity: bool = True) -> str | None:
    """Reject usage/agent aliases or locally demonstrated account mismatch before reads or rotation."""
    usage = claude_usage_credentials()
    if usage is None:
        return None
    for path in claude_agent_credentials(cfg):
        try:
            if _same_credential_file(usage, path):
                return "Claude usage login must be a separate file from the agents' credential and its source"
        except (OSError, RuntimeError):
            return "cannot establish that Claude usage and agent credential files are separate"
    measured = _as_dict(_as_dict(_read_json_file(usage)).get("claudeAiOauth"))
    for path in claude_agent_credentials(cfg):
        agent = _as_dict(_as_dict(_read_json_file(path)).get("claudeAiOauth"))
        if any(
            isinstance(measured.get(key), str) and measured[key].strip() and measured[key] == agent.get(key)
            for key in ("accessToken", "refreshToken")
        ):
            return "Claude usage login must be a separate login, not a copy of the agents' credential"
    route = os.environ.get("TAUCETI_CLAUDE_AGENT_CREDENTIAL", "environment")
    environment_token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip()
    if environment_token and environment_token == measured.get("accessToken"):
        return "Claude usage login must be a separate login from the agents' environment token"
    if not check_identity or sys.platform == "darwin":
        return None  # Identity follows mirroring; macOS agent selection changes separately.
    agent = _as_dict(_as_dict(_read_json_file(claude_agent_credentials(cfg)[0])).get("claudeAiOauth"))
    if route == "environment" and environment_token and environment_token != agent.get("accessToken"):
        return None  # Opaque setup tokens offer no account field to compare; operator asserts identity.
    first, second = _claude_identity(measured), _claude_identity(agent)
    if any(first[kind] and second[kind] and first[kind].isdisjoint(second[kind]) for kind in first):
        return "Claude usage login and agent credential identify different accounts"
    return None


def _write_json_atomic(path: Path, data: dict) -> None:
    """Non-corrupting credential-file write: a UNIQUE temp file in the same dir (a concurrent writer
    can't consume ours), preserve the existing mode (else 0600), fsync, then atomic rename. Raises on
    failure so the caller treats it as 'unavailable' rather than crashing. (Cross-process serialization
    vs the official CLIs is handled by --isolate-home giving each worker its own credential copy.)"""
    import tempfile

    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = 0o600
    fd, tmpname = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmpname, mode)
        os.replace(tmpname, path)
    except OSError:
        try:
            os.unlink(tmpname)
        except OSError:
            pass
        raise


def _codex_toml(path: Path) -> dict | str | None:
    """One Codex config or requirements file: its table, None when it is absent, or an `unreadable:`
    reason."""
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, tomllib.TOMLDecodeError) as e:
        return f"unreadable:{type(e).__name__}"
    return data if isinstance(data, dict) else "unreadable:not-a-table"


def _codex_store_setting(path: Path) -> str | None:
    """The `cli_auth_credentials_store` one Codex config file sets: None when the file or the key is
    absent, the value when it is a string, an `unreadable:` reason otherwise."""
    data = _codex_toml(path)
    if not isinstance(data, dict):
        return data
    if "cli_auth_credentials_store" not in data:
        return None
    value = data["cli_auth_credentials_store"]
    return value if isinstance(value, str) else "unreadable:non-string-value"


def _codex_managed_preferences() -> bool:
    """Whether a managed com.openai.codex preference exists; an unreadable directory counts as one."""
    # os.scandir, not Path.glob: glob skips directories it cannot list instead of raising.
    name = "com.openai.codex.plist"
    try:
        with os.scandir(CODEX_MANAGED_PREFERENCES) as entries:
            for entry in entries:
                if entry.name == name:
                    return True
                if entry.is_dir(follow_symlinks=False):
                    with os.scandir(entry.path) as inner:
                        if any(e.name == name for e in inner):
                            return True
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


@contextmanager
def _stop_deferred():
    """Hold SIGTERM and SIGINT until the block ends, then deliver them to the handlers they had. The
    token endpoint retires a refresh token when it answers, so an exchange unwound before its write
    leaves only the consumed one on disk. The wait for the refresh lock is bounded by the caller's lock
    timeout and each network operation by the request timeout."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    pending: list[int] = []
    previous = {
        sig: signal.signal(sig, lambda signum, _frame: pending.append(signum))
        for sig in (signal.SIGTERM, signal.SIGINT)
    }
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, signal.SIG_DFL if handler is None else handler)
        for sig in dict.fromkeys(pending):
            signal.raise_signal(sig)


def _read_marker(p: Path) -> str | None:
    try:
        with p.open() as stream:
            value = stream.read(4097).strip()
        return value if value and len(value) <= 4096 else None
    except (OSError, UnicodeError):
        return None


# Written in place of the operator's real codex refresh token in mirrored worker auth.json. codex-cli
# >=0.139 won't parse an auth.json missing `refresh_token`; with a valid access token it never uses it,
# so this constant satisfies the parser while the worker still holds no token that could rotate the
# operator's single-use credential. See _mirror_creds_file.
CODEX_RT_PLACEHOLDER = "rt.0.tauceti-worker-placeholder-never-a-real-refresh-token"


def _mirror_creds_file(
    src: Path,
    dst: Path,
    *,
    block_key: str,
    tok_key: str,
    rt_key: str,
    rt_placeholder: str | None = None,
) -> dict | None:
    """Copy src -> dst WITHOUT the operator's real refresh token, whenever src's access token differs from
    the copy we hold (or that copy still carries a real refresh token to strip). src is the operator's
    single-writer live credential file and is authoritative — including across an account switch, where the
    operator rotates to a *different* account whose token carries an unrelated (often earlier) expiry. We do
    NOT compare expiry: a torn read of src surfaces as invalid JSON, which `_read_json_file` turns into None
    and we skip on below (dst left untouched), so a partial read can never present as a valid-but-stale
    credential for an expiry check to catch. Within one account the operator only refreshes forward, so the
    only thing an expiry comparison ever actually rejected was a legitimate account switch to a token with an
    earlier expiry — wedging the worker on the prior account until the two accounts' expiries happened to
    cross. A missing/unreadable src leaves dst untouched — never blank a good copy. The real refresh token is
    never copied through, so nothing in the worker (pacer or spawned agent) can rotate the operator's
    single-use token and invalidate their copy.

    rt_placeholder: when None, the refresh-token field is omitted entirely (Claude). When set, the field is
    written with this constant value instead — codex-cli >=0.139 refuses to parse an auth.json that lacks
    `refresh_token`, but with a valid (frequently re-mirrored) access token it never reads or rotates it,
    so a placeholder satisfies the parser while keeping the guarantee that the worker holds no real refresh
    token. (Verified: codex runs read-only `exec` with a bogus refresh_token and leaves it untouched.)

    Returns the source credential this call mirrored from (whether or not it had to write), or None when
    the source was unusable and the copy was left as it was."""
    sd = _as_dict(_read_json_file(src))
    if not sd:
        return None  # source unreadable this cycle — keep what we have
    sblk = _as_dict(sd.get(block_key))
    stok = sblk.get(tok_key)
    if not _str_or_none(stok):
        return None  # no usable source access token — nothing to mirror
    dd = _as_dict(_read_json_file(dst))
    dblk = _as_dict(dd.get(block_key))
    if rt_placeholder is not None:
        if _codex_mirror_matches(sd, dd):
            return sd  # same login, access token current, refresh field already normalized
    elif dblk.get(tok_key) == stok and dblk.get(rt_key) is None:
        return sd  # access token current AND refresh field already normalized
    # else: a changed access token (a same-account refresh OR a switch to a different account), or a real
    # refresh token still present (e.g. the once-only isolate_home seed copied the full creds) — re-write,
    # replacing the refresh token with the placeholder (or omitting). src is authoritative; we do not second-
    # guess it by comparing expiry (see the docstring — that only ever wedged the worker across switches).
    out = dict(sd)
    blk = dict(sblk)
    if rt_placeholder is None:
        blk.pop(rt_key, None)
    else:
        blk[rt_key] = rt_placeholder
    out[block_key] = blk
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        _write_json_atomic(dst, out)
    except OSError:
        pass  # best-effort; a failed mirror just keeps the prior copy
    return sd


_CODEX_IDENTITY_TOKENS = ("access_token", "account_id", "id_token")
_CODEX_IDENTITY_FIELDS = ("auth_mode", "OPENAI_API_KEY")


def _codex_mirror_matches(source: dict, mirror: dict) -> bool:
    """Whether `mirror` is the mirrored form of `source`: the same login and access token, with the
    refresh token replaced by the placeholder. Comparing the access token alone would treat a copy as
    current when the source kept the token but changed the login around it."""
    src_tokens, dst_tokens = _as_dict(source.get("tokens")), _as_dict(mirror.get("tokens"))
    return (
        dst_tokens.get("refresh_token") == CODEX_RT_PLACEHOLDER
        and all(src_tokens.get(k) == dst_tokens.get(k) for k in _CODEX_IDENTITY_TOKENS)
        and all(source.get(k) == mirror.get(k) for k in _CODEX_IDENTITY_FIELDS)
    )


def _mirror_codex_creds(home: Path) -> dict | None:
    src_codex = _read_marker(codex_dir(home) / ".tauceti-creds-source")
    if not src_codex:  # absent on homes seeded before this marker existed
        return None
    return _mirror_creds_file(
        Path(src_codex) / "auth.json",
        codex_dir(home) / "auth.json",
        block_key="tokens",
        tok_key="access_token",
        rt_key="refresh_token",
        rt_placeholder=CODEX_RT_PLACEHOLDER,
    )


def codex_mirror_current(home: Path, *, mirror: bool = True, attempts: int = 3) -> bool:
    """Mirror an isolated worker's Codex copy from its source, and say whether the copy may be used.

    mirror_creds() deliberately keeps the copy when the source is missing or unreadable, so a torn
    read never blanks a good credential. Keeping the file is right; running on it is not: once the
    operator has logged out or removed that login, the copy is a credential nobody still holds, and
    nothing would stop the worker spending it. So agents may launch on the copy only while the source
    holds a usable access token and the copy is the mirror of it.

    The copy is compared with the source this call just mirrored from, never a second read, so a
    rotation landing between the two cannot refuse a copy that was current a moment ago. A source
    caught mid-write, or a mirror that could not be written, is retried briefly before refusing.
    `mirror=False` compares without writing, for reads that must not touch credential files. An
    API-key login is not mirrored, so its seeded copy is usable while the source holds the same key.

    True for a worker that is not isolated (no marker, outside an isolated data home): it reads the
    operator's live login directly, so there is no copy to go stale."""
    directory = codex_dir(home)
    marker = directory / ".tauceti-creds-source"
    if not os.path.lexists(marker):
        data_home = os.environ.get("TAUCETI_DATA_HOME")
        return not data_home or directory != Path(data_home) / ".codex"
    for attempt in range(attempts):
        if attempt:
            time.sleep(0.2)
        source = _mirror_codex_creds(home) if mirror else None
        copy = _as_dict(_read_json_file(directory / "auth.json"))
        if source is None:
            # Not mirrored (an API-key login, which mirroring does not follow, or a cache-only read):
            # compare with the source as it stands.
            recorded = _read_marker(marker)
            source = _as_dict(_read_json_file(Path(recorded) / "auth.json")) if recorded else {}
            if _str_or_none(source.get("OPENAI_API_KEY")) and not _as_dict(source.get("tokens")).get("access_token"):
                if all(source.get(k) == copy.get(k) for k in _CODEX_IDENTITY_FIELDS):
                    return True  # the seeded API key is still the source's key
                continue
            if mirror or not _str_or_none(_as_dict(source.get("tokens")).get("access_token")):
                continue
        if _codex_mirror_matches(source, copy):
            return True
    return False


def require_codex_mirror(models: str | None, cfg) -> None:
    """Refuse to launch Codex on an isolated copy whose source login is gone or has changed beyond
    what mirroring could follow. The pacer checks this when it selects a provider; this is the same
    check at launch, for paths that do not consult the pacer (--quota-cmd, reviews, resumed turns) and
    for a login removed between selection and launch. `models` is a model or a comma-separated list."""
    if "codex" not in (part.strip() for part in (models or "").split(",")):
        return
    home = getattr(cfg, "home", None)
    if home is None:
        if not os.environ.get("TAUCETI_DATA_HOME"):
            return  # not a worker process; nothing was isolated
        home = Path.home()
    if not codex_mirror_current(home):
        source = _read_marker(codex_dir(home) / ".tauceti-creds-source")
        fix = (
            f"sign in there again (CODEX_HOME={shlex.quote(source)} codex login), or check that the worker can "
            f"update {codex_dir(home) / 'auth.json'}"
            if source
            else "start this worker with a fresh --worker-id"
        )
        raise NoProgress(
            "this worker's isolated Codex login could not be confirmed against the login it was copied from "
            f"{'(' + source + ') ' if source else ''}; {fix}"
        )


def mirror_creds(cfg: Config) -> None:
    """Keep an isolated worker's credential copies in step with the operator's real, externally-refreshed
    files — without ever using a refresh token. The operator runs their own processes that rotate
    ~/.claude/.credentials.json and ~/.codex/auth.json (they own the single-use refresh token); the worker
    only READS those and mirrors any changed access token into its isolated home, refresh token stripped
    (including across an operator account switch, whose new token may carry an earlier expiry).
    No-op when not isolated (no seed marker ⇒ the worker reads the live file directly). Safe to call every
    pacer cycle and before every bubble launch: in steady state it is two small reads + a string compare
    and no write.

    macOS skips the CLAUDE half only. There the login Keychain is the store, so there is no source file
    to mirror and the keychain-first pacer and _stage_claude_creds_for_bubble handle it instead. Codex
    keeps a FILE on every platform, including macOS, and isolate_home writes its source marker there too
    — so returning early for the whole function left an isolated macOS worker pinned to whatever account
    was seeded, forever: never re-synced after an operator account switch, and still holding the real
    refresh token the once-only seed copied verbatim, which is exactly what this function exists to
    strip."""
    if sys.platform != "darwin":
        iso_claude = claude_dir(cfg.home)
        src_claude = _read_marker(iso_claude / ".tauceti-creds-source")
        if src_claude:
            _mirror_creds_file(
                Path(src_claude) / ".credentials.json",
                iso_claude / ".credentials.json",
                block_key="claudeAiOauth",
                tok_key="accessToken",
                rt_key="refreshToken",
            )
    _mirror_codex_creds(cfg.home)
    iso_agy = cfg.home / ".gemini" / "antigravity-cli"
    src_agy = _read_marker(iso_agy / ".tauceti-creds-source")
    if src_agy:
        sd = _read_json_file(Path(src_agy) / "antigravity-oauth-token")
        stok = _as_dict(_as_dict(sd).get("token")).get("access_token")
        if isinstance(stok, str) and stok:
            dst = iso_agy / "antigravity-oauth-token"
            dd = _read_json_file(dst) or {}
            dtok = _as_dict(dd.get("token")).get("access_token")
            if dtok != stok or dd.get("id_token_email") != sd.get("id_token_email"):
                dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                try:
                    _write_json_atomic(dst, sd)
                except OSError:
                    pass


def _jwt_claims(token: str | None) -> dict:
    """Best-effort decode of a JWT's payload. These tokens are read for IDENTITY ONLY — never to make
    an authorization decision — so an unparseable one degrades to "unknown account" rather than raising:
    the signature is not checked, and a forged token would only mislabel a credential the forger already
    holds. Returns {} for anything that is not a decodable JWT payload object."""
    if not isinstance(token, str) or token.count(".") != 2:
        return {}
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}
    return claims if isinstance(claims, dict) else {}


def _as_dict(value) -> dict:
    """A dict, or {} for anything else. Every level of a credential file is attacker-adjacent in the
    weak sense that we do not control who wrote it — a partially-written file, a hand-edited one, or a
    future codex schema change all arrive here as valid JSON of the wrong SHAPE. Reading it must degrade
    to "unknown account" (which fails closed) rather than raising an AttributeError out of a doctor row
    or a preflight check."""
    return value if isinstance(value, dict) else {}


def _str_or_none(value) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


@dataclass(frozen=True)
class _TokenIdentity:
    """The identity ONE token asserts. Kept per-token, and never merged field-by-field across tokens:
    an account id from one token beside an email from another describes an account that may not exist.
    Correlation is the whole point — see CodexAccount.of()."""

    account_id: str | None
    email: str | None
    plan: str | None

    @classmethod
    def of(cls, claims: dict) -> _TokenIdentity:
        auth = _as_dict(claims.get("https://api.openai.com/auth"))
        profile = _as_dict(claims.get("https://api.openai.com/profile"))
        return cls(
            account_id=_str_or_none(auth.get("chatgpt_account_id")) or _str_or_none(claims.get("chatgpt_account_id")),
            # codex's own decoder accepts the email from either the namespaced profile claim or the top
            # level, so we read both rather than assuming one shape.
            email=_str_or_none(profile.get("email")) or _str_or_none(claims.get("email")),
            plan=_str_or_none(auth.get("chatgpt_plan_type")) or _str_or_none(claims.get("chatgpt_plan_type")),
        )

    @property
    def empty(self) -> bool:
        return not (self.account_id or self.email or self.plan)


# Why each non-file credential store makes --account unverifiable. Phrased as the reason codex will not
# be reading auth.json, since that is the fact the operator has to act on.
_STORE_WHY = {
    "keyring": "it keeps the credential in the platform keyring instead",
    "ephemeral": "it holds the credential only in memory, and persists nothing",
    "auto": "it prefers the platform keyring whenever one is available, so which store is authoritative "
    "depends on the machine the agent runs on",
}


def _store_reason(store: str, cfg_path: Path, checkout: Path) -> str:
    """One sentence naming what makes auth.json non-authoritative, phrased as the thing to act on."""
    if store == "project-layer":
        return (
            f"{checkout}/.codex/config.toml exists, and a trusted project config layer overrides the "
            f"user one — so TauCeti cannot tell which store codex will use for a round that runs in "
            f"that checkout"
        )
    if store.startswith("unreadable:"):
        return f"{cfg_path} could not be read ({store.split(':', 1)[1]}), so its credential store is unknown"
    why = _STORE_WHY.get(store, "TauCeti does not recognise that store and will not assume it is the file")
    return f'{cfg_path} sets cli_auth_credentials_store = "{store}", so {why}'


def _para(text: str) -> str:
    """Wrap one paragraph for a terminal. These messages interpolate email addresses of wildly varying
    length, so hand-wrapped source lines go ragged for the operators who most need to read them.

    Never split a long word: the long words here are paths and email addresses, and both must survive
    intact to be copied, pasted, or compared. Default textwrap would break them at their hyphens
    (`kevin-other@…`, `/home/kim/.codex-tauceti`), so an over-width line is the lesser evil."""
    return textwrap.fill(" ".join(text.split()), width=88, break_long_words=False, break_on_hyphens=False)


@dataclass(frozen=True)
class CodexAccount:
    """Which ChatGPT account a Codex credential will spend under.

    `conflict` means the credential's own identity claims disagree with each other, which is what a
    half-written auth.json looks like (an external swapper interrupted between fields, say). We report
    it rather than picking a winner: a mismatch we describe wrongly is worse than one we decline to
    resolve, since the whole point of --account is to be believed."""

    auth_mode: str | None
    account_id: str | None
    email: str | None
    plan: str | None
    conflict: bool = False

    @property
    def describes_an_account(self) -> bool:
        """False for an API-key credential, which carries no ChatGPT account identity at all."""
        return bool(self.account_id or self.email)

    def matches(self, requested: str) -> bool:
        """--account accepts either the email or the workspace UUID; both are what the operator can
        actually see (the email in ChatGPT's UI, the UUID in `tauceti doctor`)."""
        want = requested.strip().lower()
        return bool(want) and want in {v.lower() for v in (self.email, self.account_id) if v}

    def describe(self) -> str:
        who = self.email or self.account_id or f"an unidentified {self.auth_mode or 'unknown'} credential"
        return f"{who} (plan: {self.plan})" if self.plan else who


class Quota:
    """Read and share subscription usage; observation never sends a model request."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.cache_dir = cfg.quota_cache

    @staticmethod
    def _fingerprint(*parts: str | None) -> str | None:
        """A short, stable id for the credentials a cache entry was fetched under. Returns None when there
        is nothing to fingerprint (no creds), which never matches a stored fp, so the cache reads as a miss."""
        raw = "|".join(p for p in parts if p)
        return hashlib.sha256(raw.encode()).hexdigest()[:16] if raw else None

    def _usage_dir(self, provider: str) -> Path:
        if provider == "claude" and getattr(self, "cfg", None) is not None:
            # The existing credential-source marker follows isolation back to the login user's
            # source. It works across worker ids, checkouts and projects without a service or setup.
            return getattr(self, "_claude_usage_directory", None) or (
                self._claude_creds_source() / CLAUDE_QUOTA_DIRNAME / "usage"
            )
        return self.cache_dir

    def _raw_path(self, provider: str, fp: str | None = None) -> Path:
        directory = self._usage_dir(provider)
        # Keep accounts separate when the operator switches the active credential. Only a hash,
        # never a credential, is included in the filename or the cached payload.
        suffix = f"-{self._fingerprint(fp) or 'none'}" if directory != self.cache_dir else ""
        return directory / f"quota-{provider}{suffix}.json"

    def _fetch_usage(self, provider: str, url: str, headers: dict, fp: str | None):
        if getattr(self, "_cache_only", False):
            raise LocalUsageUnavailable
        self._usage_attempted = getattr(self, "_usage_attempted", set()) | {provider}
        from .quota_audit import record

        self._usage_token_fps = getattr(self, "_usage_token_fps", {})
        self._usage_token_fps[provider] = self._fingerprint(headers.get("Authorization", "").removeprefix("Bearer "))
        cfg = getattr(self, "cfg", None)
        state = getattr(cfg, "state", None)
        directory = (Path(state).parent if state is not None else self.cache_dir) / "quota-requests"
        entry = _read_json_file(self._raw_path(provider, fp))
        at = entry.get("fetched_at") if isinstance(entry, dict) else None
        metadata = dict(
            request=uuid4().hex,
            worker=getattr(cfg, "wid", None),
            provider=provider,
            credential_fp=self._fingerprint(fp),
            cache_age_s=max(0, time.time() - at) if _finite_num(at) else None,
        )
        # These are actual attempts, not status reads. A killed request can retain a start
        # without a finish. No raw URL, credential, request headers, or response body is recorded.
        record(directory, event="request", **metadata)
        start = time.monotonic()
        try:
            response = _http_get_json(url, headers)
        except GitHubError as error:
            record(
                directory,
                event="response",
                duration_s=time.monotonic() - start,
                error_type=type(error).__name__,
                **metadata,
            )
            raise
        code, _payload, retry_after = response
        if getattr(response, "retry_after_raw", None) and retry_after is None:
            log(f"{provider} quota: ignoring invalid or excessive Retry-After (over 24 hours); using bounded backoff")
        record(
            directory,
            event="response",
            duration_s=time.monotonic() - start,
            status=code,
            retry_after_s=retry_after,
            retry_after_raw=getattr(response, "retry_after_raw", None),
            server_request_id=getattr(response, "request_id", None),
            **metadata,
        )
        # A subsequent telemetry outage must not erase a known credential rejection.
        refusal = self._auth_refusal_path(provider, fp)
        try:
            if code == 401:
                refusal.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                _write_json_atomic(refusal, {"code": code})
                self._raw_path(provider, fp).unlink(missing_ok=True)
            elif code == 200:
                refusal.unlink(missing_ok=True)
        except OSError:
            pass
        return response

    def _auth_refusal_path(self, provider: str, fp: str | None) -> Path:
        credential = getattr(self, "_usage_token_fps", {}).get(provider, fp)
        return self._usage_dir(provider) / f"auth-refusal-{provider}-{self._fingerprint(credential) or 'none'}.json"

    def launch_credential(self, provider: str) -> str | None:
        """Freeze identity BEFORE launch, so a later account switch cannot receive its refusal."""
        try:
            if provider == "claude":
                oauth, _ = self._claude_creds()
                token = (oauth or {}).get("accessToken")
            elif provider == "agy":
                return self._agy_fp()
            else:
                token = ((self._codex_creds() or {}).get("tokens") or {}).get("access_token")
            return self._fingerprint(token)
        except Exception:
            return None  # unavailable identity must never prevent a launch

    def local_credentials(self, provider: str, reader, known: dict):
        """Canonical source for local wake hints, without mirroring or Keychain calls.

        The reader supplies bounded JSON reads. Normal launch accessors still
        own credential synchronization and verification of the identity used.
        """
        if provider == "claude":
            source = self._claude_creds_source()
            usage = claude_usage_credentials()
            value = (
                known.get(provider)
                if sys.platform == "darwin" and usage is None
                else _as_dict(reader(usage or source / ".credentials.json")).get("claudeAiOauth")
            )
        elif provider == "agy":
            source = self._agy_creds_source()
            value = {"source": str(source)}
            inst = source / "installation_id"
            state = source / "jetski_state.pbtxt"
            tok = source / "antigravity-oauth-token"
            if _safe_exists(inst):
                try:
                    value["installation_id"] = inst.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    pass
            if _safe_exists(state):
                value["has_state"] = True
            if _safe_exists(tok):
                value["has_oauth_token"] = True
                tok_data = _as_dict(reader(tok))
                email = tok_data.get("id_token_email")
                if isinstance(email, str) and email:
                    value["id_token_email"] = email
        else:
            source = self._codex_creds_source()
            value = reader(source / "auth.json")
        return source, value

    def claude_stream_identity(self, agent_env: dict) -> tuple[str, str] | None:
        """(credential fingerprint, account key) from ONE credential snapshot, frozen at launch so an
        account switch cannot receive this run's readings (a renewal on the same account can; see
        _claude_stream_fp). None when unavailable, or when the agent's own credential is not tied to
        that account: an agent authenticating with $CLAUDE_CODE_OAUTH_TOKEN, or a separate usage login
        whose account is not verified to be the agents'. Never raises, since stream sharing must not
        become a launch dependency."""
        try:
            if str(agent_env.get("CLAUDE_CODE_OAUTH_TOKEN") or "").strip() or (
                claude_usage_credentials() is not None and not claude_usage_identity_verified(self.cfg)
            ):
                return None
            oauth, _ = self._claude_creds()
            fp = self._fingerprint((oauth or {}).get("accessToken"))
            return (fp, self._claude_account_key(oauth)) if fp else None
        except Exception:
            return None

    def _claude_stream_fp(self, launch_fp: str, account: str) -> str | None:
        """The credential fingerprint a stream reading is stored under, or None to drop it.

        Pacing looks a reading up by the CURRENT token's fingerprint, so a token renewed during a long
        run would strand every later reading under the launch fingerprint. Follow a renewal only when
        the current credential names a provider ACCOUNT id (not an organization or email, which several
        accounts can share) and the launch account key is that same id; any other id means the login
        changed, or cannot be shown not to have, and this run's readings must not describe it. Keep the
        launch fingerprint when the credential is unreadable or names no account id, or when the launch
        account is only known by the credential's location, which cannot tell a renewal from a login to
        another account. Rechecked at most every CLAUDE_STREAM_CREDS_RECHECK_S. Never raises."""
        now = time.time()
        cached = getattr(self, "_claude_stream_creds", None)
        if cached is None or now - cached[0] >= CLAUDE_STREAM_CREDS_RECHECK_S:
            try:
                oauth, _ = self._claude_creds()
                ids = [(oauth or {}).get(k) for k in ("accountUuid", "account_uuid", "accountId")]
                key = next((f"account:{i}" for i in ids if isinstance(i, str) and i), None)
                cached = (now, self._fingerprint((oauth or {}).get("accessToken")), key)
            except Exception:
                cached = (now, None, None)
            self._claude_stream_creds = cached
        _, current, key = cached
        if not current or current == launch_fp or not account.startswith("account:"):
            return launch_fp
        if key is None:
            return launch_fp
        return current if key == account else None

    @contextmanager
    def _try_usage_lock(self, account: str):
        """The endpoint fetcher's lock (see _usage_lock), taken WITHOUT waiting: yields False when a
        fetch or another writer holds it, or when no usage directory can be locked. Selects the same
        shared fallback as _usage_lock when the credential directory is read-only."""
        fd = None
        for attempt in range(2):
            try:
                directory = self._usage_dir("claude")
                directory.mkdir(parents=True, exist_ok=True, mode=0o700)
                fd = os.open(directory / f"fetch-{self._fingerprint(account)}.lock", os.O_CREAT | os.O_WRONLY, 0o600)
                break
            except OSError:
                if attempt or getattr(self, "cfg", None) is None or hasattr(self, "_claude_usage_directory"):
                    break
                self._claude_usage_directory = self._claude_usage_fallback()
        if fd is None:
            yield False
            return
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                yield False
                return
            yield True
        finally:
            os.close(fd)

    def note_claude_stream_windows(
        self, windows: object, identity: tuple[str, str] | None, observed_at: float | None = None
    ) -> bool:
        """Share a usage reading that a Claude agent's own stream reported, so the next pacing decision
        need not ask the rate-limited usage endpoint. Returns whether it was stored.

        `identity` comes from claude_stream_identity() at launch; the entry is keyed by that credential,
        or by its renewal on the same account (see _claude_stream_fp), exactly like an endpoint reading
        for the same token. The reading must describe both gating
        windows with clocks still running, and is then judged like an endpoint reading (TTL, resets,
        pacing). It is written only under the endpoint fetcher's lock, never waiting for it, so the
        stream keeps draining and a busy lock just skips this reading. Under that lock it never replaces
        a reading observed later, never lowers a stored figure for the same window, and never recreates
        an entry for a credential the endpoint rejected (HTTP 401): renewal must still see that
        rejection. It does not end a usage-endpoint cooldown."""
        if not identity:
            return False
        launch_fp, account = identity
        fp = self._claude_stream_fp(launch_fp, account)
        if not fp:
            return False
        observed_at = time.time() if observed_at is None else observed_at
        payload = _claude_stream_payload(windows, observed_at)
        if payload is None:
            return False
        valid_until = _claude_valid_until(_claude_readings(payload, observed_at), observed_at)
        if valid_until is None:
            return False
        with self._try_usage_lock(account or fp) as held:
            if not held:
                return False
            rejection = _read_json_file(self._auth_refusal_path("claude", fp))
            if isinstance(rejection, dict) and rejection.get("code") == 401:
                return False
            existing = _read_json_file(self._raw_path("claude", fp))
            if isinstance(existing, dict) and existing.get("fp") == fp:
                at = existing.get("fetched_at")
                if _finite_num(at) and at >= observed_at:
                    return False
                if _finite_num(at) and isinstance(existing.get("payload"), dict):
                    # Usage only rises inside a window, but an event can restate an agent's older
                    # headers. Never lower a stored figure for the same window (same reset clock).
                    for old in _claude_readings(existing["payload"], at):
                        new = payload[_FLAT_KEY[old.window]]
                        if (
                            old.state == STATE_ACTIVE
                            and old.used is not None
                            and old.resets_at is not None
                            and abs(old.resets_at - _parse_iso(new["resets_at"])) <= CLAUDE_RESET_SKEW_S
                        ):
                            new["utilization"] = max(new["utilization"], old.used)
            return self._store_raw("claude", payload, fp, valid_until, observed_at, source="claude-stream")

    def _model_refusal_path(self, provider: str, credential: str) -> Path:
        return self._usage_dir(provider) / f"model-refusal-{provider}-{self._fingerprint(credential)}.json"

    def _claude_usage_fallback(self) -> Path:
        source = self._fingerprint(str(self._claude_creds_source()))
        return self.cache_dir.parent.parent / ".quota-usage" / source

    def _model_refusal_paths(self, provider: str, credential: str) -> list[Path]:
        primary = self._model_refusal_path(provider, credential)
        paths = [primary]
        if provider == "claude" and getattr(self, "cfg", None) is not None:
            paths += [
                self._claude_creds_source() / CLAUDE_QUOTA_DIRNAME / "usage" / primary.name,
                self._claude_usage_fallback() / primary.name,
            ]
        return list(dict.fromkeys(paths))

    def note_model_refusal(self, provider: str, credential: str | None) -> None:
        if not credential:
            return
        at = time.time()
        for path in self._model_refusal_paths(provider, credential):
            try:
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                _write_json_atomic(path, {"at": at, "until": at + RATE_LIMIT_RECHECK_MAX_S})
                return
            except OSError:
                pass  # try the same state fallback as the pacer, without acquiring its fetch lock

    def _model_refusal(self, provider: str) -> Provider | None:
        credential = getattr(self, "_usage_token_fps", {}).get(provider)
        if not credential:
            return None
        now, left = time.time(), 0
        for path in self._model_refusal_paths(provider, credential):
            record = _read_json_file(path)
            if not isinstance(record, dict):
                continue
            at, until = record.get("at"), record.get("until")
            if _finite_num(at) and _finite_num(until) and at <= now < until <= at + RATE_LIMIT_RECHECK_MAX_S:
                left = max(left, until - now)
        if not left:
            return None
        return Provider(
            provider,
            False,
            None,
            error=f"{provider} model reported a subscription limit; retrying later",
            retry_after=left,
            model_refusal=True,
        )

    def _with_model_refusal(self, provider: str, result: Provider) -> Provider:
        # Preserve stronger evidence and authentication recovery, rather than hiding
        # a real 401 or an exhausted quota window behind the short model retry.
        if result.available or result.telemetry_unavailable or _unavail_reason(result)[0]:
            return self._model_refusal(provider) or result
        return result

    def _telemetry_failure(self, provider: str, fp: str | None, error: str, *, code=None, retry_after=None) -> Provider:
        rejection = _read_json_file(self._auth_refusal_path(provider, fp))
        if isinstance(rejection, dict) and rejection.get("code") == 401:
            return Provider(
                provider, False, None, error=f"{provider} usage HTTP {rejection['code']} (credential rejected)"
            )
        # Old positive readings never authorize launches after expiry. An observed exhaustion
        # remains a negative fact until THAT window resets, even if the ordinary TTL expired.
        exhausted = []
        entry = _read_json_file(self._raw_path(provider, fp))
        if isinstance(entry, dict) and entry.get("fp") == fp:
            at, payload = entry.get("fetched_at"), entry.get("payload")
            if _finite_num(at) and at <= time.time() and isinstance(payload, dict):
                if provider == "claude":
                    previous, _ = self._from_cached_claude((payload, at))
                elif provider == "agy":
                    previous = self._agy_from_payload(payload, at)
                else:
                    previous = self._codex_from_payload(payload, at)
                exhausted = [
                    w
                    for w in previous.windows
                    if w.status == "exhausted" and _finite_num(w.resets_at) and w.resets_at > time.time()
                ]
        return Provider(
            provider,
            False,
            None,
            windows=exhausted,
            error=error,
            next_eligible=min((w.resets_at for w in exhausted), default=None),
            retry_after=retry_after,
            rate_limited=code == 429,
            telemetry_unavailable=True,
        )

    @contextmanager
    def _usage_lock(self, account: str, fp: str | None = None):
        directory = self._usage_dir("claude")
        fd = None
        acquired = True
        try:
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(directory / f"fetch-{self._fingerprint(account)}.lock", os.O_CREAT | os.O_WRONLY, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                cached = self._cached_claude(fp)
                reusable = False
                if cached is not None:
                    prov, _ = self._from_cached_claude(cached)
                    now = time.time()
                    reusable = now - cached[1] < CLAUDE_USAGE_REFRESH_S and (
                        prov.available or (prov.next_eligible or 0) > now
                    )
                if reusable:
                    acquired = False  # use existing headroom while the sibling refreshes
                else:
                    # At the pace-recovery boundary, wait for the sibling's fresh verdict.
                    # Returning the old refusal would put every lock loser back to sleep.
                    fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError:
            if fd is not None:
                os.close(fd)
                fd = None
            if getattr(self, "cfg", None) is not None and not hasattr(self, "_claude_usage_directory"):
                # Container credentials are commonly mounted read-only. Use the shared worker-state
                # root in that case, rather than losing caching or requiring a writable credential.
                self._claude_usage_directory = self._claude_usage_fallback()
                with self._usage_lock(account, fp) as acquired:
                    yield acquired
                return
            # Keep the in-process cooldown and any readable cache when sharing is unavailable.
            # Failure to write diagnostics must not prevent a usable provider from running.
            pass
        try:
            yield acquired
        finally:
            if fd is not None:
                os.close(fd)

    def _cached_entry(self, provider: str, fp: str | None) -> dict | None:
        """The whole validated cache entry — {payload, fetched_at, ...} — for a caller that needs to know
        WHEN the payload was true, not just what it says. See _cached_raw for the payload alone."""
        p = self._raw_path(provider, fp)
        d = getattr(self, "_cache_reader", _read_json_file)(p)
        if not isinstance(d, dict):
            return None
        # A cache entry is only valid for the SAME account it was fetched under. When the operator rotates
        # to a different account (or an external refresh swaps the token), fp changes ⇒ the stale entry is
        # for the wrong account and must be re-fetched immediately, not served until the TTL lapses.
        if d.get("fp") != fp:
            return None
        # The fetch time is what a cached payload is judged against (see _cached_claude), so it has to be
        # a real past instant — CHECKED BEFORE it is used in arithmetic, since a corrupt entry can hold a
        # string or a list where a number belongs and subtracting that raises inside the pacer. An age
        # beyond the TTL is stale; a negative one places the reading in the future, where the budget line
        # is higher, and would hand back a verdict nothing supports. Every one of those is a cache miss:
        # re-fetching is cheap and always correct, and this is the guarantee that time alone never buys
        # permission, so it holds with no margin.
        at = d.get("fetched_at")
        if not _finite_num(at) or not 0 <= time.time() - at <= QUOTA_TTL[provider]:
            return None
        # A payload may also carry its own expiry: the point at which it stops describing the windows
        # it was fetched for (the earliest reset clock in it). The TTL is a staleness bound, NOT a
        # correctness one — a one-hour claude TTL happily spans a 5-hour window's reset, and serving
        # the entry past that reset paces the new window against the old one's usage.
        vu = d.get("valid_until")
        if isinstance(vu, (int, float)) and time.time() >= vu:
            return None
        return d

    def _cached_raw(self, provider: str, fp: str | None) -> dict | None:
        entry = self._cached_entry(provider, fp)
        return None if entry is None else entry.get("payload")

    def _store_raw(
        self,
        provider: str,
        payload: dict,
        fp: str | None,
        valid_until: float | None = None,
        fetched_at: float | None = None,
        source: str | None = None,
    ) -> bool:
        # `fetched_at` is the instant the caller OBSERVED this payload, kept whole (not truncated to the
        # second) so that re-reading the entry reproduces the verdict the caller already acted on.
        path = self._raw_path(provider, fp)
        entry = {"fetched_at": time.time() if fetched_at is None else fetched_at, "fp": fp, "payload": payload}
        if valid_until is not None:
            entry["valid_until"] = valid_until
        if source is not None:
            entry["source"] = source  # diagnostics only; readers judge every entry the same way
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            _write_json_atomic(path, entry)
        except OSError:
            return False  # the successfully fetched reading is still usable by this caller
        return True

    def _cooldown_path(self, provider: str, key: str | None) -> Path:
        return self._usage_dir(provider) / f"ratelimit-{provider}-{self._fingerprint(key) or 'none'}.json"

    def _scope_cooldown(self, record, provider, key, fp):
        if (
            provider == "claude"
            and str(key).startswith("creds:")
            and fp
            and isinstance(record, dict)
            and record.get("fp") != fp
        ):
            # A path cannot prove a changed token belongs to the same account. Keep an
            # anti-storm pause from the ORIGINAL refusal without transferring an hours-long ban.
            until, wait = record.get("until"), record.get("wait")
            if _finite_num(until) and _finite_num(wait) and 0 < wait <= USAGE_RETRY_AFTER_SANITY_S:
                record = {
                    **record,
                    "until": min(until, until - wait + RATE_LIMIT_RECHECK_MAX_S),
                    "wait": min(wait, RATE_LIMIT_RECHECK_MAX_S),
                }
        return record

    def _cooldown(self, provider: str, key: str | None, fp: str | None = None) -> tuple[float, int | None]:
        """(seconds until this account's usage endpoint may be asked again, the HTTP status that started
        the wait), or (0, None) when nothing holds it back.

        Kept on disk beside the cache, one record per account, so it binds every caller sharing this
        cache: an `auto` loop re-reads both providers before each round, and without this a healthy
        codex kept the loop busy while it re-asked a rate-limited Claude endpoint after every round."""

        memory = self._scope_cooldown(
            _COOLDOWNS.get((str(self._usage_dir(provider)), provider, key or "")), provider, key, fp
        )
        disk = self._scope_cooldown(_read_json_file(self._cooldown_path(provider, key)), provider, key, fp)
        memory, disk = _cooldown_left(memory), _cooldown_left(disk)
        specific = (0.0, None)
        if provider == "claude" and str(key).startswith("creds:") and fp:
            specific = self._cooldown(provider, f"{key}|credential:{fp}")
        forbidden = (0.0, None)
        credential = getattr(self, "_usage_token_fps", {}).get(provider)
        if credential and not str(key).startswith("forbidden:"):
            forbidden = self._cooldown(provider, f"forbidden:{credential}")
        return max(memory, disk, specific, forbidden, key=lambda left_code: left_code[0])

    def _start_cooldown(
        self, provider: str, key: str | None, code: int, retry_after: float | None, fp: str | None = None
    ) -> None:
        """Honor a plausible Retry-After; headerless transient failures use bounded backoff.
        Never shortens a longer cooldown already running.

        Never after a 401: that rejects the credential, which a wait does not fix, and a cooldown would
        let a cached reading taken under the rejected credential answer for it again."""
        if code == 401:
            return
        if code == 403 and not str(key).startswith("forbidden:"):
            # An edge challenge's Retry-After still binds these requests, but must
            # not transfer a forbidden token's pause to a newly selected credential.
            credential = getattr(self, "_usage_token_fps", {}).get(provider)
            if credential:
                self._start_cooldown(provider, f"forbidden:{credential}", code, retry_after)
            return
        if provider == "claude" and str(key).startswith("creds:") and fp:
            # Keep the original credential's complete deadline even if another account
            # subsequently replaces the source-wide anti-storm record.
            self._start_cooldown(provider, f"{key}|credential:{fp}", code, retry_after)
        path = self._cooldown_path(provider, key)
        mem = (str(self._usage_dir(provider)), provider, key or "")
        prior = _read_json_file(path) or _COOLDOWNS.get(mem) or {}
        failures = prior.get("failures", 0) if isinstance(prior, dict) else 0
        failures = min(failures, 6) if isinstance(failures, int) and failures >= 0 else 0
        if code in _TRANSIENT_USAGE_STATUSES or code == 0:  # 0 is a transport failure, not an HTTP status
            default = max(60, POLL) * 2**failures * random.uniform(1.0, 1.1)
            wait = (
                retry_after
                if _finite_num(retry_after) and 0 < retry_after <= USAGE_RETRY_AFTER_SANITY_S
                else min(default, RATE_LIMIT_RECHECK_MAX_S)
            )
        elif _finite_num(retry_after) and 0 < retry_after <= USAGE_RETRY_AFTER_SANITY_S:
            wait = retry_after
        else:
            return
        if wait <= 0:
            return
        record = {"until": time.time() + wait, "wait": wait, "code": code, "failures": failures + 1, "fp": fp}
        if not _outlasts(self._scope_cooldown(_COOLDOWNS.get(mem), provider, key, fp), record["until"]):
            _COOLDOWNS[mem] = record
        fd = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            # Re-check and write under a lock, so two callers answering at once cannot replace a longer
            # cooldown with a shorter one; write-then-rename, so a reader never sees a truncated record.
            fd = os.open(path.with_name(path.name + ".lock"), os.O_CREAT | os.O_WRONLY, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            if _outlasts(self._scope_cooldown(_read_json_file(path), provider, key, fp), record["until"]):
                return
            tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(record))
            os.replace(tmp, path)
        except OSError as e:
            log(f"{provider} quota: could not record the usage endpoint's cooldown ({e}); this process still honors it")
        finally:
            if fd is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)
                except OSError:
                    pass

    def _cooling_provider(self, provider: str, left: float, code: int | None, fp: str | None = None) -> Provider:
        """The verdict while a cooldown holds and no usable cached reading exists: the status that
        started it, and how long remains."""
        err = f"{provider} usage HTTP {code or 429}" if code != 0 else f"{provider} usage service unreachable"
        if code == 429 and provider == "claude":
            err += " (usage endpoint rate-limited; cooling down)"
        else:
            err += " (cooling down)"
        if code in _TRANSIENT_USAGE_STATUSES or code == 0:
            return self._telemetry_failure(provider, fp, err, code=code, retry_after=left)
        return Provider(provider, False, None, error=err, retry_after=left, rate_limited=code == 429)

    def _clear_cooldown(self, provider: str, key: str | None, fp: str | None = None) -> None:
        if provider == "claude" and str(key).startswith("creds:") and fp:
            self._clear_cooldown(provider, f"{key}|credential:{fp}")
        _COOLDOWNS.pop((str(self._usage_dir(provider)), provider, key or ""), None)
        try:
            self._cooldown_path(provider, key).unlink(missing_ok=True)
        except OSError:
            pass

    # --- Codex -------------------------------------------------------------
    def _codex_creds(self) -> dict | None:
        return _read_json_file(codex_dir(self.cfg.home) / "auth.json")

    def _codex_account_id(self, auth: dict) -> str | None:
        tok = _as_dict(auth.get("tokens"))
        if _str_or_none(tok.get("account_id")):
            return tok["account_id"]
        claims = _jwt_claims(tok.get("id_token"))
        return _str_or_none(claims.get("chatgpt_account_id")) or _str_or_none(claims.get("account_id"))

    def codex_account(self) -> CodexAccount | None:
        """Identity of the Codex account this worker's credential spends under, or None with no
        credential file at all.

        Read from $CODEX_HOME/auth.json, because that is the file `codex` itself reads — `codex login
        status` prints only "Logged in using ChatGPT" and no email, and the model cannot introspect its
        own account, so the credential is the single honest source.

        The ACCESS token is authoritative: it is what the request goes out under, and a refresh rotates
        it, so where the tokens could ever drift it is the one that describes the spend. Other tokens
        contribute a field only when their own account id agrees with it — an account id from one token
        beside an email from another would name an account that need not exist, and --account would then
        accept an address the credential does not actually spend under."""
        auth = self._codex_creds()
        if auth is None:
            return None
        auth = _as_dict(auth)
        tok = _as_dict(auth.get("tokens"))
        access = _TokenIdentity.of(_jwt_claims(tok.get("access_token")))
        ident = _TokenIdentity.of(_jwt_claims(tok.get("id_token")))
        bare_id = _str_or_none(tok.get("account_id"))

        # Authoritative account id: the access token's, else the id token's, else the bare field.
        account_id = access.account_id or ident.account_id or bare_id
        seen_ids = {v.lower() for v in (access.account_id, ident.account_id, bare_id) if v}
        conflict = len(seen_ids) > 1  # two tokens naming different accounts ⇒ we refuse to pick

        def _corroborated(field: str) -> tuple[str | None, bool]:
            """The field's value from every token that is talking about `account_id`, and whether those
            tokens disagree. A token with no account id of its own cannot be correlated, so it is not
            consulted: silence is safer than an uncheckable claim."""
            vals = [
                getattr(t, field)
                for t in (access, ident)
                if getattr(t, field) and t.account_id and account_id and t.account_id.lower() == account_id.lower()
            ]
            # With no account id anywhere there is nothing to correlate against, and exactly one token
            # speaking is unambiguous — the id-token-only credential.
            if not account_id:
                vals = [getattr(t, field) for t in (access, ident) if getattr(t, field)]
            return (vals[0] if vals else None, len({v.lower() for v in vals}) > 1)

        email, email_conflict = _corroborated("email")
        plan, _ = _corroborated("plan")
        return CodexAccount(
            auth_mode=_str_or_none(auth.get("auth_mode")),
            account_id=account_id,
            email=email,
            plan=plan,
            conflict=conflict or email_conflict,
        )

    def _codex_credentials_store(self, directory: Path | None = None) -> str | None:
        """Why auth.json may NOT be the credential codex uses, or None when it provably is.

        The invariant is deliberately one-sided: None means VERIFIED file-backed, so every path that
        cannot establish that must return a reason, not None. Anything else turns "we could not tell"
        into "we checked and it is fine", which is the fail-open this whole guard exists to prevent.

        codex 0.146.0 takes `cli_auth_credentials_store`, one of file/keyring/auto/ephemeral. Unset
        resolves to `file` — `codex doctor --json` reports `auth storage mode = File` for an empty
        CODEX_HOME — so a MISSING config file is the one non-file-valued case that is still verified.

        `auto` is refused with keyring and ephemeral: it prefers a platform keyring whenever one is
        available, so which store wins depends on the machine the agent lands on, and keyring
        availability can change between here and launch. Only the exact string `file` passes; codex
        itself rejects `" FILE "` and friends, so normalising them would be inventing an agreement it
        does not have.

        `directory` is the CODEX_HOME whose config to read, by default this worker's own."""
        # NOT "codex would fail to start anyway" for an unreadable file: a permission or transient I/O
        # error can clear before launch, and TauCeti's entitlement probe passes --ignore-user-config, so
        # some codex invocations start happily on a config we could not read. We simply do not know.
        value = _codex_store_setting((directory or codex_dir(self.cfg.home)) / "config.toml")
        if value is not None and value != "file":
            return value
        # A trusted project-level config layer overrides the user one — verified against 0.146.0: a
        # trusted <project>/.codex/config.toml setting `ephemeral` makes doctor report Ephemeral even
        # when the user config says `file`. Host rounds launch codex with cwd set to the checkout, so
        # that layer applies to them. Resolving codex's trust rules here would mean reimplementing them,
        # so the presence of such a file is itself disqualifying: it is absent in every ordinary
        # checkout, so this costs nothing until someone actually has one.
        checkout = getattr(self.cfg, "checkout", None)  # tolerate the lightweight cfg stubs tests build
        if checkout is not None and _safe_exists(Path(checkout) / ".codex" / "config.toml"):
            return "project-layer"
        return None

    def _codex_creds_source(self) -> Path:
        """The credential location the OPERATOR must edit to change this worker's Codex account. Under an
        isolated home that is NOT the file we read: we read a mirror, and isolate_home leaves a marker
        naming the real one. Telling an isolated worker's operator to re-login into the mirror would send
        them to a file mirror_creds() overwrites from the original on the next round."""
        d = codex_dir(self.cfg.home)
        src = _read_marker(d / ".tauceti-creds-source")
        return Path(src) if src else d

    def codex_account_problem(self, requested: str) -> str | None:
        """None if this worker's Codex credential is the account the operator asked for; otherwise the
        message to fail with. Actionable by construction: every branch ends in a command to run, because
        the operator hitting this cannot see which account they are on by any other means."""
        # Sync from the operator's real credential FIRST. Under an isolated home we otherwise read a
        # mirror that run_round only refreshes later, so an operator who has just switched accounts
        # would be told to switch to the account they are already on — the worst possible false alarm
        # for a check whose entire value is being believed.
        mirror_creds(self.cfg)
        acct = self.codex_account()
        src = self._codex_creds_source()

        # codex consults CODEX_API_KEY / CODEX_ACCESS_TOKEN BEFORE its persisted credential store, and
        # TauCeti's agent launcher clears only OPENAI_API_KEY. Either variable would therefore let the
        # round spend an account we never inspected, while --account reported a clean pass. There is no
        # honest way to check them (an opaque key names no account), so refuse to certify anything.
        for var in ("CODEX_API_KEY", "CODEX_ACCESS_TOKEN"):
            if os.environ.get(var, "").strip():
                return _para(
                    f"--account {requested}, but ${var} is set in this environment. codex reads that "
                    f"ahead of {src}/auth.json, so the round could spend a credential TauCeti cannot "
                    f"identify and did not check. Unset ${var} and re-run, so the account named by the "
                    f"credential file is the account that actually pays."
                )
        # auth.json is only the credential codex uses while its store mode is `file`. Under `keyring` or
        # `ephemeral` codex ignores the file completely — but a file left over from before the switch
        # stays on disk, so reading it would confidently certify an account codex is not using. That
        # fails OPEN, which is the one direction this check must never fail.
        store = self._codex_credentials_store()
        if store is not None:
            return (
                _para(
                    f"--account {requested} cannot be verified: "
                    f"{_store_reason(store, codex_dir(self.cfg.home) / 'config.toml', self.cfg.checkout)}. "
                    f"Any account TauCeti read from {src}/auth.json could be one codex is not using."
                )
                + "\n\n"
                + _para(
                    "Make codex's credential store provably `file` — its default, so unset or "
                    'cli_auth_credentials_store = "file", with no project-level override — if you want '
                    "--account to be verifiable, or drop --account and accept that the paying account "
                    "is unchecked."
                )
            )
        # Every command we print names the credential store it acts on, ALWAYS — even when that is the
        # default ~/.codex. A bare `codex logout` targets whatever store the reader's shell resolves to,
        # so an operator running under a custom or per-worker $CODEX_HOME who copy-pastes it would revoke
        # an unrelated account's session: the exact harm this message is warning them about. We cannot
        # reliably tell whether src IS their default either — under an isolated home $HOME has already
        # been repointed, so Path.home() is the worker's, not the operator's. Being explicit is never
        # wrong; guessing sometimes is.
        pfx = f"CODEX_HOME={shlex.quote(str(src))} "

        def switch_with(lead: str, *, logout: bool = True) -> str:
            """The switch instructions under a branch-appropriate lead-in — "switch" is the wrong verb
            when there is no credential yet, and `logout` has nothing to revoke then either."""
            return (
                _para(lead)
                + "\n\n"
                + (f"    {pfx}codex logout\n" if logout else "")
                + f"    {pfx}codex login       # sign in as {requested}\n\n"
                + _para(
                    f"Codex has no account picker — it completes as whichever ChatGPT account your "
                    f"browser is already signed into. If that is not {requested}, sign out of "
                    f"chatgpt.com first, or paste the URL codex prints into a private window."
                )
                + "\n\n"
                + _para("Then re-run TauCeti; this check will confirm it took.")
            )

        isolated = (
            _para("To keep both accounts on this machine you can use an isolated $CODEX_HOME, like this:")
            + "\n\n"
            + f"    CODEX_HOME=~/.codex-tauceti codex login       # sign in as {requested}\n"
            + f"    CODEX_HOME=~/.codex-tauceti tauceti work --agent codex --account {requested}"
        )
        if acct is None:
            # _read_json_file conflates "absent" with "unreadable or not JSON". Distinguish them here:
            # telling someone to log in when the file is right there but corrupt sends them to the
            # wrong remedy, and quietly logging in over a corrupt file could destroy a live session.
            if _safe_exists(codex_dir(self.cfg.home) / "auth.json"):
                return _para(
                    f"--account {requested}, but the Codex credential at {src}/auth.json could not be "
                    f"read — it is unreadable or not valid JSON, so TauCeti cannot tell which account "
                    f"it would spend under. Check its permissions and contents before re-running; if it "
                    f"is genuinely corrupt, `{pfx}codex login` will rewrite it."
                )
            return (
                _para(f"--account {requested}, but there is no Codex credential at {src}.")
                + "\n\n"
                + switch_with("To authenticate this machine's Codex:", logout=False)
            )
        if not acct.describes_an_account:
            # An API-key credential is a valid way to run codex, but it carries no ChatGPT account
            # identity, so --account cannot be honoured either way. Say that, rather than reporting a
            # mismatch against an account that does not exist.
            kind = "an API key" if acct.auth_mode == "apikey" else f"a {acct.auth_mode or 'unrecognised'} credential"
            return (
                _para(
                    f"--account {requested}, but {src}/auth.json holds {kind}, which carries no ChatGPT "
                    f"account identity — --account cannot be verified against it."
                )
                + "\n\n"
                + switch_with("To run under a named ChatGPT account instead:")
            )
        if acct.conflict:
            return (
                _para(
                    f"--account {requested}, but the identity claims in {src}/auth.json disagree with "
                    f"each other, so TauCeti cannot say which account it would spend under. That is what "
                    f"a half-written credential looks like — if something was rotating it, let that "
                    f"finish before re-running."
                )
                + "\n\n"
                + switch_with("Otherwise, re-authenticate:")
            )
        if not codex_mirror_current(self.cfg.home):
            # The copy may still name the requested account, but its source is gone or no longer the
            # same login, so passing here would certify a credential the operator no longer holds.
            return switch_with(
                f"--account {requested} cannot be confirmed: this worker's Codex login is a copy of "
                f"{src}/auth.json, which no longer holds a usable login matching the copy. Sign in there again:",
                logout=False,
            )
        if acct.matches(requested):
            return None
        return (
            _para(
                f"--account {requested}, but {src}/auth.json is authenticated as {acct.describe()}. "
                f"TauCeti will not switch accounts for you."
            )
            + "\n\n"
            + switch_with("To switch this machine's Codex account:")
            + "\n\n"
            + _para(
                f"Note `codex logout` revokes {acct.email or acct.account_id}'s session, so you will "
                f"have to sign in again to use it."
            )
            + f"\n\n{isolated}"
        )

    def codex_account_fingerprint(self) -> str | None:
        """Stable, non-secret cache identity for the Codex account currently used by this worker."""
        auth = self._codex_creds() or {}
        tok = auth.get("tokens") or {}
        return self._fingerprint(self._codex_account_id(auth) or tok.get("access_token"))

    def codex(self, *, refresh: bool = False, renew: bool = False) -> Provider:
        """Read the Codex usage endpoint and report whether codex may run. `renew` is the same per-caller
        opt-in as Quota.claude's: only a caller about to act on the verdict may rotate the token."""
        result = self._codex_pass(refresh=refresh, renew=renew)
        return self._with_model_refusal("codex", result)

    def _codex_pass(self, *, refresh: bool = False, renew: bool = False) -> Provider:
        if not getattr(self, "_cache_only", False):
            # Renew before mirroring, so a rotation reaches an isolated worker's copy in the same call.
            if renew:
                self._refresh_codex_credential()
            mirror_creds(self.cfg)  # re-sync the isolated copy from the operator's fresh file
        # The pacer reads auth.json for the token it measures usage with, so it inherits the same
        # assumption --account does: that auth.json is the credential codex uses. Under a non-file
        # store it is not, and a leftover file would have us fetch and CACHE one account's usage while
        # the agent spends another — pacing against the wrong budget in whichever direction happens to
        # be wrong. This costs no request; it turns a silent mispace into a stated reason.
        store = self._codex_credentials_store()
        if store is not None:
            return Provider(
                "codex",
                False,
                None,
                error=f"codex credential store is not verifiably the file TauCeti paces against ({store})",
            )
        auth = self._codex_creds()
        self._wait_identities = getattr(self, "_wait_identities", {}) | {"codex": auth}
        if not auth:
            return Provider("codex", False, None, error="no ~/.codex/auth.json")
        # Cache-only reads must not write the copy; mirror_creds above already did when allowed.
        if not codex_mirror_current(self.cfg.home, mirror=not getattr(self, "_cache_only", False)):
            return Provider(
                "codex",
                False,
                None,
                error=f"isolated Codex login no longer matches a usable login at {self._codex_creds_source()}",
            )
        # Prefer the stable account id so a same-account token refresh keeps the cache; fall back to the
        # token itself when no id is available.
        fp = self._codex_account_id(auth) or self._fingerprint((auth.get("tokens") or {}).get("access_token"))
        self._usage_token_fps = getattr(self, "_usage_token_fps", {})
        self._usage_token_fps["codex"] = self._fingerprint((auth.get("tokens") or {}).get("access_token"))
        cached = self._cached_codex(fp)
        left, cooled_by = self._cooldown("codex", fp)
        if cached is not None and (left or not refresh):
            return replace(self._codex_from_payload(*cached), rate_limited=cooled_by == 429)
        if left:
            return self._cooling_provider("codex", left, cooled_by, fp)
        tok = (auth.get("tokens") or {}).get("access_token")
        if not tok:
            return Provider("codex", False, None, error="no codex access_token")
        headers = {"Authorization": f"Bearer {tok}", "User-Agent": "codex-cli"}
        acct = self._codex_account_id(auth)
        if acct:
            headers["ChatGPT-Account-Id"] = acct
        # ONE instant for this response, taken BEFORE the request rather than after it. Every codex clock
        # is a duration REMAINING, measured when the server built the snapshot; anchoring it to the moment
        # the bytes finished arriving would push the deadline out by however long the fetch took, which is
        # the same expiry bug in miniature. Anchoring early can only expire the entry sooner than it must.
        observed_at = time.time()
        try:
            code, payload, retry_after = self._fetch_usage("codex", CODEX_USAGE_URL, headers, fp)
        except GitHubError as e:
            if isinstance(e, UsageTransportError):
                self._start_cooldown("codex", fp, 0, None)
            # Re-read the entry rather than reusing the tuple from before the request: a usage fetch can
            # block for its whole timeout, and an entry that was live when we set out may have passed its
            # window's reset while we waited.
            still = self._cached_codex(fp)
            if still is not None:
                return self._codex_from_payload(*still)
            if isinstance(e, UsageTransportError):
                return self._telemetry_failure("codex", fp, str(e), retry_after=self._cooldown("codex", fp)[0])
            return Provider("codex", False, None, error=str(e))
        # Without $TAUCETI_CODEX_AUTO_REFRESH=1 the worker never refreshes (the operator owns the single-use refresh
        # token). On expiry the access token simply reads as unavailable until the operator's external
        # refresher rotates it and mirror_creds picks it up next cycle.
        if code != 200 or not payload:
            if code == 401 and renew and self._refresh_codex_credential(force=True):
                return self._codex_pass(refresh=True)
            self._start_cooldown("codex", fp, code, retry_after)
            retry_after = retry_after or self._cooldown("codex", fp)[0] or None
            if code == 401:
                retry_after = None
            still = self._cached_codex(fp) if code != 401 else None
            if still is not None:
                return replace(self._codex_from_payload(*still), rate_limited=code == 429)
            err = "codex token expired; refresh left to the operator" if code == 401 else f"codex usage HTTP {code}"
            if code in _TRANSIENT_USAGE_STATUSES:
                return self._telemetry_failure("codex", fp, err, code=code, retry_after=retry_after)
            return Provider("codex", False, None, error=err, retry_after=retry_after, rate_limited=code == 429)
        self._clear_cooldown("codex", fp)
        # Cache ONLY a payload whose windows say when they roll, and only until the first of those. The
        # endpoint reports time REMAINING, so re-reading an entry later would otherwise re-anchor every
        # window to the new present: the reset slides away, and past its real reset the entry describes a
        # window that has already rolled. An unresolvable payload is not pinned at all — re-reading it is
        # the only thing that can resolve it.
        valid_until = _codex_valid_until(payload, observed_at)
        if valid_until is not None:
            self._store_raw("codex", payload, fp, valid_until, observed_at)
        return self._codex_from_payload(payload, observed_at)

    def _cached_codex(self, fp: str | None) -> tuple[dict, float] | None:
        """A cached codex payload WITH the instant it describes, or None when it must not be served. As
        for Claude (see _cached_claude), the fetch time is what the payload is judged against: codex
        reports every clock as seconds REMAINING, so reading those numbers at a later instant silently
        restates them about the present.

        The expiry is RE-DERIVED here rather than trusted from the entry. `_cached_entry` enforces
        whatever was stored, but an entry written before this rule existed carries no expiry at all, and
        that is exactly the population whose reset can already have passed."""
        entry = self._cached_entry("codex", fp)
        payload = None if entry is None else entry.get("payload")
        at = None if entry is None else entry.get("fetched_at")
        if not isinstance(payload, dict) or not _finite_num(at):
            return None
        valid_until = _codex_valid_until(payload, float(at))
        if valid_until is None or time.time() >= valid_until:
            return None
        return payload, float(at)

    def _codex_from_payload(self, payload: dict, now: float | None = None) -> Provider:
        """`now` is the instant the payload describes — its fetch time for a cached one, not the present.
        Every clock here is a REMAINING duration, so anchoring it to a later instant would quietly move
        the window's reset out to meet it."""
        now = time.time() if now is None else now
        rl = payload.get("rate_limit") or {}
        limit_reached = bool(rl.get("limit_reached"))
        wins = []
        for key in ("primary_window", "secondary_window"):
            w = rl.get(key)
            # An explicitly null / absent window does not apply to this account, so SKIP it — do not emit
            # an 'unknown' window that would fail-closed on a window that simply isn't there. The codex
            # usage endpoint dropped the short `secondary_window` for pro accounts, now reporting a single
            # weekly window in `primary_window` with the other null; the old positional parse read that
            # null as 'usage unknown' and pinned codex out.
            if w is None:
                continue
            # A window that IS present but is not an object is malformed, NOT 'not applicable' — coerce it to
            # an empty dict so it falls through as an 'unknown' window (fail-closed) rather than being silently
            # dropped, which would let a garbage value read as confirmed-under-pace. A present-but-well-formed
            # window that merely drops `used_percent` also classifies as 'unknown' below (the schema-drift guard).
            if not isinstance(w, dict):
                w = {}
            # The same clock check the cache expiry uses, so a window can never be paced against numbers
            # that were too broken to pin an entry on: a negative or boolean `reset_after_seconds` used to
            # compute an elapsed fraction of its own, and at 100% elapsed the budget is the whole quota,
            # so a low usage figure beside a nonsense clock read as `under-pace`.
            clocks = _codex_clocks(w)
            elapsed = None
            resets = None
            if clocks is not None:
                lim, ra = clocks
                elapsed = (lim - ra) / lim * 100
                resets = now + ra
            # Name by the window's own length, not its position: the endpoint has reordered which slot
            # carries the ~5h vs the ~7d window, and a positional label would call a weekly window 'session'.
            raw_lim = w.get("limit_window_seconds")
            name = "session" if _finite_num(raw_lim) and raw_lim <= 24 * 3600 else "weekly"
            wins.append(_classify_window(name, w.get("used_percent"), elapsed, resets, limit_reached, "codex"))
        # No usable window at all ⇒ fail-closed (unavailable), never fail-OPEN on an empty all(...) that
        # is vacuously True.
        avail = bool(wins) and all(x.status == "under-pace" for x in wins) and not limit_reached
        nxt = self._next_eligible(wins, now, "codex")
        return Provider("codex", avail, "gpt-5" if avail else None, wins, None, nxt)

    def _codex_effective_store(self, directory: Path | None = None) -> str | None:
        """_codex_credentials_store for a CODEX_HOME, with the administrator layers resolved in
        Codex's order: a requirements file or managed preference overrides the user's config.toml,
        which overrides the system config. None only when every layer that applies says file or is
        silent; a layer that exists but cannot be read is a reason, as it is for the user's."""
        if _codex_managed_preferences():
            return "managed-preferences"
        for path in CODEX_REQUIREMENT_FILES:
            value = _codex_store_setting(path)
            if value is not None and value != "file":
                return value
        if reason := self._codex_credentials_store(directory):
            return reason
        if _codex_store_setting((directory or codex_dir(self.cfg.home)) / "config.toml") is None:
            value = _codex_store_setting(CODEX_SYSTEM_CONFIG)
            if value is not None and value != "file":
                return value
        return None

    def _codex_launch_dirs(self) -> list[Path]:
        """Every directory the worker starts Codex from on this host: the checkout (authoring, repair,
        overlap fixes), the state directory (the model-access probe), and the fresh directories made per
        launch for the progress writer, an overlap scan and the security audit, each represented by a
        not-yet-existing child of the directory it is made in."""
        dirs = []
        if (checkout := getattr(self.cfg, "checkout", None)) is not None:
            dirs.append(Path(checkout))
        if (state := getattr(self.cfg, "state", None)) is not None:
            state = Path(state)
            dirs += [
                state,
                state / "progress/writing/writer-",
                state / "overlap-runs/run-",
            ]
        dirs.append(Path(tempfile.gettempdir()) / "tauceti-security-review-")
        return dirs

    def _codex_project_store(self) -> str | None:
        """Why a project layer Codex may load for one of its launch directories may set a store other
        than file, or None. Codex reads .codex/config.toml in every directory from its working directory
        up to the project root, above the user layer; the root depends on `project_root_markers`, which
        a cloud default can set, so every ancestor up to / is read instead."""
        home = codex_dir(self.cfg.home)
        skip = {Path(os.path.abspath(home)), home.resolve()}
        seen: set[Path] = set()
        for directory in self._codex_launch_dirs():
            for base in {Path(os.path.abspath(directory)), directory.resolve()}:
                for ancestor in (base, *base.parents):
                    dot = ancestor / ".codex"
                    if dot in seen or dot in skip:
                        continue
                    seen.add(dot)
                    value = _codex_store_setting(dot / "config.toml")
                    if value is not None and value != "file":
                        return f"project:{value}"
        return None

    def _refresh_codex_credential(self, *, force: bool = False) -> bool:
        """Codex's counterpart of _refresh_claude_credential: rotate the operator's source auth.json when
        its access token has expired or is about to, and report whether the file changed. Unlike
        Claude's it runs on macOS, where Codex also keeps a file.

        Its opt-in is $TAUCETI_CODEX_AUTO_REFRESH=1, not --auto-refresh. The Codex CLI renews the same
        file without taking TauCeti's lock, so only the operator can say that no `codex` session or
        other refresher shares it; --auto-refresh asserts that for the Claude credential alone.

        It stands down when codex's credential store is not verifiably that file: a keyring login can
        share the refresh token a leftover auth.json still carries, and spending it here would log that
        login out. An isolated worker spends the source's token, so the source directory's own config
        must pass as well as the worker's, each resolved with Codex's administrator layers, and no
        project layer reachable from a directory the worker launches Codex from may set another store.

        A workspace cloud policy or an enrolled `config_server` (directly or through `[gateway]`) can
        also set the store, as a default or as a requirement that outranks the user's config.toml, so
        the plan must be one Codex fetches no cloud policy for, or one the operator names, and no
        configuration server may be enrolled.

        The credential is renewed where it lives: a symlinked auth.json is renewed at its target, as
        Codex does, and a hard-linked one or one whose mirror is the same file is left alone."""
        try:
            if not codex_auto_refresh(os.environ.get("TAUCETI_CODEX_AUTO_REFRESH")):
                return False
        except ValueError as e:
            log(f"codex credential: not renewing ({e})")
            return False
        source = self._codex_creds_source()
        if self._codex_effective_store() is not None or self._codex_effective_store(source) is not None:
            return False
        if self._codex_project_store() is not None:
            return False
        tokens = _as_dict(_as_dict(_read_json_file(source / "auth.json")).get("tokens"))
        plans = {_TokenIdentity.of(_jwt_claims(tokens.get(key))).plan for key in ("access_token", "id_token")} - {None}
        try:
            named = codex_refresh_plans(os.environ.get("TAUCETI_CODEX_REFRESH_PLANS"))
        except ValueError as e:
            log(f"codex credential: not renewing ({e})")
            return False
        if not plans or not plans <= CODEX_NO_CLOUD_POLICY_PLANS | named:
            return False
        if any(
            key in _as_dict(_codex_toml(path))
            for path in CODEX_REQUIREMENT_FILES
            for key in ("config_server", "gateway")
        ):
            return False
        credentials = _codex_credential_target(source / "auth.json")
        if credentials is None:
            return False
        prov = credential_refresh.provider("codex", credentials=credentials)
        if prov.mirror is not None and _same_file(prov.mirror, credentials):
            log(f"codex credential: not renewing ({credentials} is also the refresh mirror)")
            return False
        if not credential_refresh.renewable(prov):
            return False
        if not force:
            expiry = credential_refresh.expires_at(prov)
            if expiry is None or expiry > time.time() + CODEX_REFRESH_SKEW_S:
                return False
        try:
            with _stop_deferred():
                result = credential_refresh.refresh_if_due(
                    prov,
                    CODEX_REFRESH_SKEW_S,
                    force=force,
                    attempt_interval_seconds=CODEX_REFRESH_RETRY_S,
                    lock_timeout_seconds=CODEX_REFRESH_LOCK_WAIT_S,
                )
        except (OSError, RuntimeError, ValueError) as e:
            log(f"codex credential: refresh failed ({e}) — codex stays unavailable until it is renewed")
            return False
        if result == "refreshed":
            log(f"codex credential: access token renewed ({prov.credentials})")
            return True
        return False

    # --- Claude ------------------------------------------------------------
    def _claude_creds(self) -> tuple[dict | None, bool]:
        """Returns (oauth_block, from_keychain). The block is Claude Code's {accessToken, refreshToken,
        expiresAt, ...}. On macOS the login Keychain is authoritative (the CLI stores creds there, not in
        a file), so we read it FIRST and only fall back to a file; from_keychain marks creds we must NOT
        refresh/persist, since rotating the shared token would log out the operator's claude. Reading the
        Keychain first also means a credentials file we materialize for the bubble never shadows the live
        Keychain here. On Linux the file is the store. A usage login (claude_usage_credentials) replaces
        all of these on every platform: it is a file only the pacer reads."""
        usage = claude_usage_credentials()
        if usage is not None:
            return _as_dict(_as_dict(_read_json_file(usage)).get("claudeAiOauth")) or None, False
        if sys.platform == "darwin":
            kc = _claude_keychain_creds()
            if kc and kc.get("claudeAiOauth"):
                return kc.get("claudeAiOauth"), True
        d = _read_json_file(claude_dir(self.cfg.home) / ".credentials.json")
        block = d.get("claudeAiOauth") if d else None
        if block:
            # On macOS a file is only a Keychain mirror sharing the one refresh token, so it must never be
            # refreshed even when the Keychain read failed; on Linux the file is the store and refreshable.
            return block, sys.platform == "darwin"
        return None, False

    def _refresh_claude_credential(self, *, force: bool = False) -> bool:
        """Rotate this worker's Claude access token when it has expired or is about to, and report
        whether the credential on disk actually changed.

        An unattended `tauceti work --loop` has nobody to re-run `claude` for it, so without this a token
        expiry ends the run: every poll reads HTTP 401 and sleeps.

        OFF unless the operator sets --auto-refresh / $TAUCETI_AUTO_REFRESH=1, and that is a deliberate
        default. Both providers issue single-use refresh tokens: exchanging one retires it. TauCeti can
        serialize its OWN processes on this host (the flock below), but it cannot serialize an
        interactive `claude` sharing the file, a second refresher, or a copy of the credential on another
        machine — for any of those, a rotation here logs the other one out, and only the operator knows
        whether the file is exclusively this worker's. So the default is to leave the token alone and
        report Claude unavailable, which is recoverable; the opt-in says "nothing else uses this file".

        Even when opted in it is skipped where the token still is not ours to spend:

          * macOS, where the login Keychain is the store and any file beside it shares the operator's one
            refresh token — rotating it would log out their interactive claude;
          * a credential with no real refresh token, which is exactly what a worker MIRROR is. The Docker
            deployment strips it on purpose and runs one dedicated refresher; the worker must not race it.

        `force` is for the case where the stored expiry said the token was fine and the endpoint said
        otherwise. Both paths are rate-limited by markers beside the credential, shared across every
        worker on the host, so a credential that can no longer be rotated is retried at a bounded rate
        rather than once per poll, and a rotation another process just performed is not immediately
        spent again. A failure is reported and swallowed: an unrefreshable credential still reads as an
        unavailable provider, which is the honest answer.

        With a usage login (claude_usage_credentials) that file is the one rotated, on macOS too, and
        the agents' credential is left alone."""
        usage = claude_usage_credentials()
        if usage is not None and claude_usage_configuration_problem(self.cfg):
            return False
        if os.environ.get("TAUCETI_AUTO_REFRESH") != "1" or (sys.platform == "darwin" and usage is None):
            return False
        # The ORIGINAL, never the mirror the pacer reads: mirror_creds overwrites the mirror from the
        # original every cycle, so rotating the mirror would be undone and leave the real credential
        # expired. _claude_creds_source resolves the isolate_home marker for exactly this.
        prov = credential_refresh.provider(
            "claude", credentials=usage or self._claude_creds_source() / ".credentials.json"
        )
        if usage is not None:
            # $TAUCETI_REFRESH_MIRROR is the copy agents launch from, and it must keep their own token.
            prov = replace(prov, mirror=None)
        if not credential_refresh.renewable(prov):
            return False
        if not force:
            # Pre-check before taking the lock: renewal is offered on every loop poll, and the common
            # answer is "nothing to do". Reading the expiry costs one small read and no writes at all.
            expiry = credential_refresh.expires_at(prov)
            if expiry is None or expiry > time.time() + CLAUDE_REFRESH_SKEW_S:
                return False
        before = _claude_access_token(prov.credentials)
        try:
            result = credential_refresh.refresh_if_due(
                prov,
                CLAUDE_REFRESH_SKEW_S,
                force=force,
                attempt_interval_seconds=CLAUDE_REFRESH_RETRY_S,
            )
        except (OSError, RuntimeError, ValueError) as e:
            log(f"claude credential: refresh failed ({e}) — claude stays unavailable until it is renewed")
            return False
        if result == "refreshed":
            log(f"claude credential: access token renewed ({prov.credentials})")
            self._carry_claude_reading(before, _claude_access_token(prov.credentials))
            return True
        return False

    def _carry_claude_reading(self, old_token: str | None, new_token: str | None) -> bool:
        """After this worker renewed its own token, keep the cached usage reading for the new one.

        The cache is keyed by access token, so a renewal otherwise leaves the next pacing read nothing
        but the rate-limited usage endpoint, and a 429 there would park the worker with no reading at
        all. A refresh-token exchange returns a token for the same account, so the reading still
        describes it and is judged exactly as before (its own fetch time, TTL and resets). Only under
        the fetcher's lock, never waited for; never over an entry the new token already has; never
        raises. A credential the endpoint rejected (HTTP 401) has no entry left to carry."""
        try:
            old, new = self._fingerprint(old_token), self._fingerprint(new_token)
            if not old or not new or old == new:
                return False
            oauth, _ = self._claude_creds()
            with self._try_usage_lock(self._claude_account_key(oauth)) as held:
                if not held:
                    return False
                entry = _read_json_file(self._raw_path("claude", old))
                if not isinstance(entry, dict) or entry.get("fp") != old or not isinstance(entry.get("payload"), dict):
                    return False
                if _read_json_file(self._raw_path("claude", new)) is not None:
                    return False
                return self._store_raw(
                    "claude",
                    entry["payload"],
                    new,
                    entry.get("valid_until"),
                    entry.get("fetched_at"),
                    entry.get("source"),
                )
        except Exception:
            return False

    def claude(self, *, refresh: bool = False, renew: bool = False) -> Provider:
        result = self._claude_read(refresh=refresh, renew=renew)
        if claude_usage_credentials() is not None:
            route = os.environ.get("TAUCETI_CLAUDE_AGENT_CREDENTIAL")
            scope = (
                f"work credential route: {route}"
                if route
                else ("host credential inspection; review/audit credentials checked when work starts")
            )
            result = replace(result, credential_scope=scope)
        return result

    def _claude_read(self, *, refresh: bool = False, renew: bool = False) -> Provider:
        """Read the Claude usage endpoint and report whether opus may run. PURE: it reads, it never
        spends. A dashboard refresh, `tauceti status`, and an `auto` selection that ends up picking
        codex must all be able to call this without making a Claude request.

        `renew` is the one exception, and it is opt-in per caller rather than a property of the read.
        Rotating an access token spends no quota, but it consumes a single-use refresh token and
        rewrites the operator's credential file, which is not something an inspection command may do
        behind their back. Only callers that are about to act on the verdict pass it: the loop driver
        pacing towards a round, the round resolving the model it will launch, and the launch stage.

        The state machine, per window and independent of the sibling window (they reset on separate
        clocks, so neither may be inferred from the other):

          active                 → paced normally, and both windows gate. Only STRICTLY under the pace
                                   budget counts as launchable; sitting on the budget is a soft block.
          absent / malformed     → HARD block naming the window and the offending condition. An
                                   unreadable quota constraint is not the same as no constraint.
          idle                   → ordinary work may start if the other limits and startup pace allow it.
        """
        usage = claude_usage_credentials()
        if usage is not None:
            if problem := claude_usage_configuration_problem(self.cfg, check_identity=False):
                return Provider("claude", False, None, error=problem)
            if not getattr(self, "_cache_only", False):
                mirror_creds(self.cfg)
            if problem := claude_usage_configuration_problem(self.cfg):
                return Provider("claude", False, None, error=problem)
        # Renew before reading, then mirror, so a rotation reaches an isolated worker's copy in the same
        # call that performed it.
        if renew and not getattr(self, "_cache_only", False):
            self._refresh_claude_credential()
        if usage is None and not getattr(self, "_cache_only", False):
            mirror_creds(self.cfg)  # re-sync the isolated copy from the operator's fresh file
        oauth, _from_keychain = self._claude_creds()
        self._wait_identities = getattr(self, "_wait_identities", {}) | {"claude": oauth}
        if not oauth:
            usage = claude_usage_credentials()
            err = f"no {usage or claude_dir(self.cfg.home) / '.credentials.json'}"
            if usage is not None:
                err += " (the usage login $TAUCETI_CLAUDE_USAGE_CREDENTIALS names)"
            elif sys.platform == "darwin":
                err += ' (and no "Claude Code-credentials" Keychain entry)'
            return Provider("claude", False, None, error=err)
        unusable = self._claude_launch_credential_unusable()
        if unusable:
            return Provider("claude", False, None, error=unusable)
        # The cache is keyed by the access token: a rotation to a different account changes it (forcing a
        # re-fetch); an external same-account refresh also changes it, costing one harmless extra fetch.
        # Account cooldown identity is deliberately stable across token refreshes.
        fp = self._fingerprint(oauth.get("accessToken"))
        account = self._claude_account_key(oauth)  # from the same snapshot as the token it fetches with
        prov, _readings = self._claude_pass(fp, oauth.get("accessToken"), refresh=refresh, account=account)
        if renew and _claude_unauthorized(prov):
            # The stored expiry said the token was live and the endpoint disagreed — a clock skew, a
            # server-side revocation, or a credential rotated behind our back. Believe the endpoint over
            # the file: rotate once (rate-limited), and re-read rather than reporting a 401 we can fix.
            # Workers sharing a usage login all read the one file, so a sibling may have rotated it since
            # this read. The token it left there is then the fix, and no refresh token is spent on it.
            shared = claude_usage_credentials() is not None
            current = (self._claude_creds()[0] or {}).get("accessToken") if shared else None
            if current not in (None, oauth.get("accessToken")) or self._refresh_claude_credential(force=True):
                mirror_creds(self.cfg)
                oauth, _from_keychain = self._claude_creds()
                if oauth:
                    fp = self._fingerprint(oauth.get("accessToken"))
                    prov, _readings = self._claude_pass(
                        fp, oauth.get("accessToken"), refresh=True, account=self._claude_account_key(oauth)
                    )
        return prov

    def _claude_launch_credential_unusable(self) -> str | None:
        """Why the agents cannot launch, when a usage login answers for them and their own credential
        is known to be unusable: the file in $CLAUDE_CONFIG_DIR is missing, or it holds a token past
        its expiry that the agents cannot renew. None otherwise, and always off this route, on macOS,
        where agents read the Keychain first, and with $CLAUDE_CODE_OAUTH_TOKEN set where the agents
        inherit it and authenticate with it ahead of the file. `work` records in
        $TAUCETI_CLAUDE_AGENT_CREDENTIAL what its phases' launches receive
        (cli.claude_agent_credential_route). Only an "environment" launch uses the file in place and keeps
        a renewal; the other routes hand the agent a copy, so their file needs a live access token."""
        route = os.environ.get("TAUCETI_CLAUDE_AGENT_CREDENTIAL", "environment")
        if claude_usage_credentials() is None or (
            os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip() and route == "environment"
        ):
            return None
        if not claude_agent_file_route_supported():
            if route == "environment":
                return None  # Preserve the native macOS Keychain agent route.
            return "Claude file-only agent routes with a separate usage login need macOS file-route support (#682)"
        return claude_file_credential_problem(
            claude_dir(self.cfg.home) / ".credentials.json", renewable=route == "environment"
        )

    def _claude_pass(
        self, fp: str | None, tok: str | None, *, refresh: bool = False, account: str | None = None
    ) -> tuple[Provider, list[Reading] | None]:
        result = self._claude_usage(fp, tok, refresh=refresh, account=account)
        verdict = self._with_model_refusal("claude", result[0])
        return (verdict, None) if verdict.model_refusal else result

    def _claude_usage(
        self, fp: str | None, tok: str | None, *, refresh: bool = False, account: str | None = None
    ) -> tuple[Provider, list[Reading] | None]:
        self._usage_token_fps = getattr(self, "_usage_token_fps", {})
        self._usage_token_fps["claude"] = self._fingerprint(tok)
        if getattr(self, "_cache_only", False):
            return self._claude_pass_locked(fp, tok, refresh=False, account=account)
        # Re-read under the fetch lock: a sibling may have fetched or received a Retry-After while
        # we waited. The lock covers the network call as well as the cache/cooldown publication.
        with self._usage_lock(account or fp or "none", fp) as acquired:
            if not acquired:
                cached = self._cached_claude(fp)
                if cached is not None:
                    prov, readings = self._from_cached_claude(cached)
                    return replace(prov, rate_limited=self._cooldown("claude", account or fp, fp)[1] == 429), readings
                return Provider("claude", False, None, error="claude usage refresh in progress", retry_after=POLL), None
            return self._claude_pass_locked(fp, tok, refresh=refresh, account=account)

    def _claude_pass_locked(
        self, fp: str | None, tok: str | None, *, refresh: bool = False, account: str | None = None
    ) -> tuple[Provider, list[Reading] | None]:
        """One read of the usage endpoint (cache-aware) turned into a Provider. Returns readings=None
        when no payload was obtained at all, so the caller can tell "the endpoint would not answer"
        from "the endpoint answered something we could not use".

        A payload that came from the cache is paced against the moment it was FETCHED, never the present.
        Usage only rises inside a window, so a stale figure is a lower bound; pacing it against a budget
        that has meanwhile climbed would let a reading that was over pace when taken authorize a launch
        purely because time passed, with nothing fresh to say the quota is still there."""
        # The cooldown belongs to the ACCOUNT (see _claude_account_key), not the token the cache is keyed
        # by: renewing the token must not license asking a rate-limited endpoint again.
        account = account or fp
        cached = self._cached_claude(fp)
        left, cooled_by = self._cooldown("claude", account, fp)
        if cached is not None:
            prov, readings = self._from_cached_claude(cached)
            recent = time.time() - cached[1] < CLAUDE_USAGE_REFRESH_S
            reusable = recent and (prov.available or (prov.next_eligible or 0) > time.time())
            if left or not refresh or reusable:
                return replace(prov, rate_limited=cooled_by == 429), readings
        if left:
            return self._cooling_provider("claude", left, cooled_by, fp), None
        if not tok:
            return Provider("claude", False, None, error="no claude accessToken"), None
        headers = {"Authorization": f"Bearer {tok}", "anthropic-beta": CLAUDE_BETA, "User-Agent": "claude-code/2.1"}
        try:
            code, payload, retry_after = self._fetch_usage("claude", CLAUDE_USAGE_URL, headers, fp)
            observed_at = time.time()  # ONE instant for this response: parsed, paced and stored against it
        except GitHubError as e:
            if isinstance(e, UsageTransportError):
                self._start_cooldown("claude", account, 0, None, fp)
            # Re-read rather than reusing the tuple from before the request: a usage fetch can block for
            # its whole timeout, and an entry that was live when we set out may have passed a reset it
            # describes while we waited.
            still = self._cached_claude(fp)
            if still is not None:
                return self._from_cached_claude(still)
            if isinstance(e, UsageTransportError):
                return self._telemetry_failure(
                    "claude", fp, str(e), retry_after=self._cooldown("claude", account, fp)[0]
                ), None
            return Provider("claude", False, None, error=str(e)), None
        # A 401 here is the endpoint refusing the access token. `claude()` answers it by rotating the
        # credential once and re-reading, where the token is this worker's to rotate — see
        # _refresh_claude_credential for the cases where it is not, which are the cases this error
        # survives into. Always name the status code: an auth failure, a rate-limited endpoint and a
        # server error are different problems with different fixes, and none of them is "usage unknown".
        if code != 200 or not payload:
            self._start_cooldown("claude", account, code, retry_after, fp)
            retry_after = retry_after or self._cooldown("claude", account, fp)[0] or None
            if code == 401:
                retry_after = None
            if code == 401:
                # A rejected token must not get its old permissive sample back on the next read.
                try:
                    self._raw_path("claude", fp).unlink(missing_ok=True)
                except OSError:
                    pass
            still = self._cached_claude(fp) if code != 401 else None
            if still is not None:
                prov, readings = self._from_cached_claude(still)
                return replace(prov, rate_limited=code == 429), readings
            err = f"claude usage HTTP {code}"
            if code == 401:
                err += " (access token expired or rejected; log in again)"
            elif code == 429:
                err += " (usage endpoint rate-limited)"
            elif code == 200:
                err = "claude usage response empty"
            if code in _TRANSIENT_USAGE_STATUSES:
                return self._telemetry_failure("claude", fp, err, code=code, retry_after=retry_after), None
            return Provider("claude", False, None, error=err, retry_after=retry_after, rate_limited=code == 429), None
        # A response that is not a JSON object is not a quota verdict — and .get() on it would raise
        # inside the pacer. Name it and fail closed.
        problem = _claude_payload_problem(payload)
        if problem:
            return Provider("claude", False, None, error=problem, retry_after=retry_after), None
        readings = _claude_readings(payload, observed_at)
        # Successful telemetry ends the failure streak. It does not change the quota windows.
        self._clear_cooldown("claude", account, fp)
        # Share recognized active/idle observations; malformed or absent constraints stay uncacheable.
        # TTL and the earliest original active reset still bound every reusable observation.
        valid_until = _claude_valid_until(readings, observed_at)
        if valid_until is not None:
            self._store_raw("claude", payload, fp, valid_until, observed_at)
        return self._claude_provider(readings, now=observed_at), readings

    def _from_cached_claude(self, cached: tuple[dict, float]) -> tuple[Provider, list[Reading]]:
        """A cached payload turned into a Provider AS OF ITS FETCH TIME. Both the readings and the pacing
        are taken at that instant, so serving this entry again later can only repeat the verdict it
        already supported — never improve on it because the budget line has moved on.

        What this does NOT do is re-examine a verdict that was already permissive: an entry that was under
        pace when fetched still reads that way, even though its usage figure is only a lower bound and a
        sibling worker may have spent since. That is the deliberate availability trade behind the cache —
        an endpoint blip should not stop a fleet — bounded by the TTL, reset boundaries and the shared
        refresh interval. Time alone never turns an over-budget reading into permission."""
        payload, at = cached
        readings = _claude_readings(payload, at)
        return self._claude_provider(readings, now=at), readings

    def _cached_claude(self, fp: str | None) -> tuple[dict, float] | None:
        """A cached usage payload WITH the instant it describes, or None when it must not be served.
        Validity is BOTH conditions: the payload is fully and safely interpretable, and the wall clock has
        not yet reached any reset it represents. `_cached_raw` enforces the stored expiry; re-deriving it
        here also covers an entry written before this rule existed (and any payload whose windows no
        longer parse). A cached body that is not a JSON object is discarded outright, exactly like a
        fresh one.

        The fetch time comes back with it because a usage figure is a statement about a MOMENT. Read at a
        later one it is only a lower bound — usage never falls inside a window — so pacing it against the
        present would let a payload that was over pace when taken drift into `under-pace` on nothing but
        the clock. Callers classify it at this instant instead; see _claude_pass."""
        entry = self._cached_entry("claude", fp)
        payload = None if entry is None else entry.get("payload")
        fetched_at = None if entry is None else entry.get("fetched_at")
        if payload is None or not _finite_num(fetched_at):
            return None
        if _claude_payload_problem(payload) is not None:
            return None
        # Derive the deadline and check it has not PASSED, not merely that it exists. `_cached_entry`
        # enforces whatever expiry was stored, but an entry written before that rule carries none — and a
        # reading stays `active` for CLAUDE_RESET_SKEW_S past its reset, so "still parses" is not "still
        # describes this window".
        valid_until = _claude_valid_until(_claude_readings(payload, float(fetched_at)), float(fetched_at))
        if valid_until is None or time.time() >= valid_until:
            return None
        return payload, float(fetched_at)

    def _claude_provider(self, readings: list[Reading], *, now: float | None = None) -> Provider:
        """Recognized idle permits useful work; every active constraint still applies."""
        wins = [_window_from_reading(r, now) for r in readings]
        err = None
        if wins and all(w.status == STATE_ABSENT for w in wins):
            err = "claude usage response schema unsupported (no session or weekly record)"
        avail = bool(wins) and all(w.status in (STATUS_UNDER_PACE, STATE_IDLE) for w in wins)
        return Provider("claude", avail, "opus" if avail else None, wins, err, self._next_eligible(wins, now, "claude"))

    def _claude_from_payload(self, payload: dict) -> Provider:
        """Provider straight from a payload, without side effects — the pure parse.
        One instant for the parse and the pacing, as everywhere else: two readings of the clock would let
        the windows and the schedule disagree about when 'now' was."""
        now = time.time()
        return self._claude_provider(_claude_readings(payload, now), now=now)

    def _claude_creds_source(self) -> Path:
        """The canonical credential location this worker is measuring — the operator's real claude dir
        even when running under an isolated $HOME (isolate_home leaves a .tauceti-creds-source marker),
        or the usage login's directory, which every worker naming that login then shares."""
        usage = claude_usage_credentials()
        if usage is not None:
            return usage.parent
        d = claude_dir(self.cfg.home)
        src = _read_marker(d / ".tauceti-creds-source")
        return Path(src) if src else d

    def _claude_account_key(self, oauth: dict | None = None) -> str:
        """Stable account identity for shared usage polling and cooldowns.

        Prefer a provider account identifier; otherwise share by canonical credential
        source, or by the usage login's file, since several can share a directory.
        Separate credential copies on separate hosts do not coordinate.
        """
        if oauth is None:
            oauth, _kc = self._claude_creds()
        for key in ("accountUuid", "account_uuid", "accountId", "organizationUuid", "emailAddress"):
            val = (oauth or {}).get(key)
            if isinstance(val, str) and val:
                return f"account:{val}"
        for key in ("account", "organization"):
            blk = (oauth or {}).get(key)
            if isinstance(blk, dict):
                for sub in ("uuid", "id", "email_address"):
                    if isinstance(blk.get(sub), str) and blk[sub]:
                        return f"account:{blk[sub]}"
        return f"creds:{claude_usage_credentials() or self._claude_creds_source()}"

    @staticmethod
    def _next_eligible(windows: list[Window], now: float | None = None, provider: str | None = None) -> float | None:
        # Earliest moment a wait actually fixes something, over the windows currently blocking on TIME.
        # An exhausted window needs its reset. A window held by the PACE line does not: its usage is
        # fixed while we wait and the budget climbs, so it frees itself partway through the window (see
        # _pace_free_at). Waiting for the reset there parks a worker with quota in hand.
        #
        # `now` must be the instant the windows were OBSERVED, not the present, or the elapsed% and the
        # seconds-to-reset it is paired with describe different moments and the answer is neither
        # correct nor stable: re-reading one cached snapshot would move the wake-up every time.
        soon: list[float | None] = []
        now = time.time() if now is None else now
        for w in windows:
            if w.status in (STATUS_AT_BUDGET, STATUS_OVER_PACE):
                paced = _pace_free_at(w, now, provider)
                soon.append(w.resets_at if paced is None else paced)
            elif w.status == STATUS_EXHAUSTED:
                soon.append(w.resets_at)
        blocked = [t for t in soon if t]
        return min(blocked) if blocked else None

    # --- agy (Antigravity subscription CLI) ---------------------------------------------------------

    @staticmethod
    def _agy_target_model(model: str | None = None) -> str:
        return (model or os.environ.get("TAUCETI_AUTHORING_AGY_MODEL") or "").strip() or AUTHORING_DEFAULTS["agy"][0]

    @classmethod
    def _agy_target_models(cls, model: str | None = None) -> list[str]:
        """The models whose quota groups an agy worker spends, authoring model first.

        An agy worker authors with its authoring model (`--author-model`, which the CLI exports as
        TAUCETI_AUTHORING_AGY_MODEL, or the default) and reviews with TAUCETI_REVIEW_AGY_MODEL (or the
        default). When the two sit in different groups ("Gemini Models" and "Claude and GPT models")
        both must have room, because the pacer runs before the round knows which it will do."""
        if model:
            return [model.strip()]
        authoring = cls._agy_target_model()
        review = (os.environ.get("TAUCETI_REVIEW_AGY_MODEL") or "").strip() or AUTHORING_DEFAULTS["agy"][0]
        return [authoring] if _agy_quota_group(review) == _agy_quota_group(authoring) else [authoring, review]

    @staticmethod
    def _agy_source_home() -> Path:
        configured = (os.environ.get("TAUCETI_AGY_HOME") or "").strip()
        return Path(configured) if configured else Path(os.environ.get("HOME", os.path.expanduser("~")))

    def _agy_creds_source(self) -> Path:
        return self._agy_source_home() / ".gemini" / "antigravity-cli"

    def _agy_fp(self) -> str | None:
        src = self._agy_creds_source()
        inst = src / "installation_id"
        part = None
        if _safe_exists(inst):
            try:
                part = inst.read_text(encoding="utf-8", errors="replace").strip() or None
            except OSError:
                part = None
        tok_part = None
        tok_data = _as_dict(_read_json_file(src / "antigravity-oauth-token"))
        email = tok_data.get("id_token_email")
        if isinstance(email, str) and email:
            tok_part = email
        else:
            access_tok = _as_dict(tok_data.get("token")).get("access_token")
            if isinstance(access_tok, str) and access_tok:
                tok_part = self._fingerprint(access_tok)
        return self._fingerprint(part, tok_part, str(src))

    def _cached_agy(self, fp: str | None) -> tuple[dict, float] | None:
        entry = self._cached_entry("agy", fp)
        payload = None if entry is None else entry.get("payload")
        at = None if entry is None else entry.get("fetched_at")
        if not isinstance(payload, dict) or not _finite_num(at):
            return None
        readings = [
            r for t in self._agy_target_models() for r in _agy_readings(payload, _agy_quota_group(t), float(at))
        ]
        valid_until = _agy_valid_until(readings, float(at))
        if valid_until is None or time.time() >= valid_until:
            return None
        return payload, float(at)

    def _agy_provider(self, readings: list[Reading], model: str, *, now: float | None = None) -> Provider:
        wins = [_window_from_reading(r, now, "agy") for r in readings]
        err = None
        if wins and all(w.status == STATE_ABSENT for w in wins):
            err = "agy usage response schema unsupported (no session or weekly record)"
        avail = bool(wins) and all(w.status in (STATUS_UNDER_PACE, STATE_IDLE) for w in wins)
        return Provider("agy", avail, model if avail else None, wins, err, self._next_eligible(wins, now, "agy"))

    def _agy_from_payload(self, payload: dict, now: float | None = None, *, model: str | None = None) -> Provider:
        now = time.time() if now is None else now
        verdicts = [
            self._agy_provider(_agy_readings(payload, _agy_quota_group(t), now), t, now=now)
            for t in self._agy_target_models(model)
        ]
        blocked = [p for p in verdicts if not p.available]
        if not blocked:
            return verdicts[0]
        if len(blocked) == 1:
            return blocked[0]
        # Both groups are blocked: work resumes only once both have room. Keep every group's windows,
        # so an exhausted group still reads as a hard block when the other is only over pace.
        frees = [p.next_eligible for p in blocked]
        return replace(
            blocked[0],
            windows=[w for p in blocked for w in p.windows],
            error=next((p.error for p in blocked if p.error), None),
            next_eligible=max(frees) if all(frees) else None,
        )

    def agy(self, *, refresh: bool = False, model: str | None = None) -> Provider:
        result = self._agy_pass(refresh=refresh, model=model)
        return self._with_model_refusal("agy", result)

    def _agy_pass(self, *, refresh: bool = False, model: str | None = None) -> Provider:
        target = model
        fp = self._agy_fp()
        self._wait_identities = getattr(self, "_wait_identities", {}) | {"agy": fp}
        self._usage_token_fps = getattr(self, "_usage_token_fps", {})
        self._usage_token_fps["agy"] = fp
        # A credential rejection stands until a successful probe or a different credential (new fp)
        # clears it: neither a cached reading nor a later telemetry outage may revive old headroom.
        refusal = self._auth_refusal_path("agy", fp)
        rejected = _read_json_file(refusal)
        if isinstance(rejected, dict) and rejected.get("code") == 401:
            refused = Provider(
                "agy", False, None, error="agy authentication required (credential rejected; sign in with `agy`)"
            )
            if not refresh or self._cooldown("agy", fp)[0] or getattr(self, "_cache_only", False):
                return refused
        cached = self._cached_agy(fp)
        left, cooled_by = self._cooldown("agy", fp)
        if cached is not None and (left or not refresh):
            return replace(self._agy_from_payload(cached[0], cached[1], model=target), rate_limited=cooled_by == 429)
        if left:
            return self._cooling_provider("agy", left, cooled_by, fp)
        if getattr(self, "_cache_only", False):
            raise LocalUsageUnavailable
        self._usage_attempted = getattr(self, "_usage_attempted", set()) | {"agy"}
        from .agents import _agy_auth_dir, _parse_agy_token_json, _safe_exists, agy_process_env

        env = agy_process_env(dict(os.environ))
        env_home = Path(env.get("HOME") or str(self.cfg.home))
        iso_agy = _agy_auth_dir(env_home)
        if _safe_exists(iso_agy / ".tauceti-creds-source"):
            try:
                seeded = _parse_agy_token_json(
                    (iso_agy / "antigravity-oauth-token").read_text(encoding="utf-8", errors="replace")
                )
            except OSError:
                seeded = None
            if seeded is None:
                # Do not launch `agy -p /usage` in an isolated HOME without a usable token: print mode
                # triggers an interactive browser OAuth flow and blocks until the 30s timeout kills it.
                # Nothing is persisted, so the next probe retries seeding (a keyring outage may pass).
                return Provider(
                    "agy",
                    False,
                    None,
                    error=(
                        "agy authentication required (no usable OAuth token in the isolated worker home; "
                        "seeding from the source login or OS keyring failed; sign in with `agy`)"
                    ),
                )
        raw_cmd = os.environ.get("TAUCETI_AGY_CMD")
        base = shlex.split(raw_cmd if raw_cmd is not None else AGY_CMD) or ["agy"]
        observed_at = time.time()
        try:
            self.cfg.state.mkdir(parents=True, exist_ok=True)
            r = subprocess.run(
                [*base, "-p", "/usage", "--output-format", "json"],
                cwd=self.cfg.state,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=30,
            )
        except FileNotFoundError:
            return Provider("agy", False, None, error="agy CLI is not on PATH")
        except (subprocess.TimeoutExpired, OSError) as e:
            self._start_cooldown("agy", fp, 0, None)
            still = self._cached_agy(fp)
            if still is not None:
                return self._agy_from_payload(still[0], still[1], model=target)
            return self._telemetry_failure(
                "agy",
                fp,
                f"agy usage probe failed: {e}",
                retry_after=self._cooldown("agy", fp)[0],
            )
        payload = None
        if r.stdout and r.stdout.strip().startswith("{"):
            try:
                payload = json.loads(r.stdout)
            except ValueError:
                payload = None
        status_ok = isinstance(payload, dict) and str(payload.get("status") or "").upper() == "SUCCESS"
        if r.returncode != 0 or not isinstance(payload, dict) or not status_ok:
            detail = (
                (payload.get("error") if isinstance(payload, dict) else None)
                or r.stderr.strip()
                or r.stdout.strip()
                or f"agy /usage exit {r.returncode}"
            )
            detail = str(detail).splitlines()[-1][:240]
            low = detail.lower()
            if any(
                tok in low for tok in ("not logged in", "/login", "unauthorized", "401", "authentication", "sign in")
            ):
                try:
                    refusal.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    _write_json_atomic(refusal, {"code": 401})
                    self._raw_path("agy", fp).unlink(missing_ok=True)
                except OSError:
                    pass
                return Provider("agy", False, None, error=f"agy authentication required ({detail})")
            code = 429 if ("429" in low or "rate limit" in low or "too many requests" in low) else 503
            self._start_cooldown("agy", fp, code, None)
            retry_after = self._cooldown("agy", fp)[0] or None
            still = self._cached_agy(fp)
            if still is not None:
                return replace(self._agy_from_payload(still[0], still[1], model=target), rate_limited=code == 429)
            return self._telemetry_failure(
                "agy", fp, f"agy usage unavailable ({detail})", code=code, retry_after=retry_after
            )
        self._clear_cooldown("agy", fp)
        try:
            refusal.unlink(missing_ok=True)
        except OSError:
            pass
        readings = [
            r for t in self._agy_target_models(target) for r in _agy_readings(payload, _agy_quota_group(t), observed_at)
        ]
        valid_until = _agy_valid_until(readings, observed_at)
        if valid_until is not None:
            self._store_raw("agy", payload, fp, valid_until, observed_at)
        return self._agy_from_payload(payload, observed_at, model=target)

    # --- selection ---------------------------------------------------------
    def choose(
        self,
        forced: str | None,
        *,
        refresh: bool = False,
        renew: bool = False,
        inspect: set[str] | None = None,
        fetch: set[str] | None = None,
        previous: dict | None = None,
        refresh_providers: set[str] | None = None,
    ) -> tuple[str | None, dict]:
        """Return (agent_to_run_now or None, {codex: Provider, claude: Provider[, agy: Provider]}).

        forced in {codex, claude, agy}: only that provider counts. None/'auto': codex preferred,
        opus fallback (agy stays explicit-only). Kiro and OpenRouter agents bypass this entirely.

        `renew` is passed through to Quota.codex and Quota.claude: a caller that is about to act on the
        answer may renew an expiring access token, an inspection command may not.

        The loop's wait episode can inspect only changed/due providers, permit
        HTTP only for `fetch`, and force refresh only for `refresh_providers`.
        Uninspected siblings retain blocked verdicts from `previous`. A cache-only
        miss is unknown, never a synthetic telemetry outage that grants autonomy.
        Other callers retain the ordinary selection behaviour.
        """
        snap = {}
        for provider in ("codex", "claude") if forced in (None, "auto") else (forced,):
            if provider not in ("codex", "claude", "agy"):
                continue
            if inspect is not None and provider not in inspect:
                # A wait starts with blocked verdicts only. Reusing a restriction
                # cannot manufacture headroom when the sibling's cache expires.
                old = (previous or {}).get(provider)
                snap[provider] = (
                    old
                    if old is not None and not old.available
                    else Provider(provider, False, None, error="local usage unavailable; awaiting scheduled refresh")
                )
                continue
            self._cache_only = fetch is not None and provider not in fetch
            force = refresh and (refresh_providers is None or provider in refresh_providers)
            if provider == "claude":
                if not self._cache_only and fetch is not None:
                    self.__dict__.pop("_claude_usage_directory", None)
                elif hasattr(self, "_wait_cache_directory"):
                    self._claude_usage_directory = self._wait_cache_directory
            try:
                renewing = renew and not self._cache_only
                if provider == "codex":
                    snap[provider] = self.codex(refresh=force, renew=renewing)
                elif provider == "agy":
                    snap[provider] = self.agy(refresh=force)
                else:
                    snap[provider] = self.claude(refresh=force, renew=renewing)
            except LocalUsageUnavailable:
                snap[provider] = Provider(
                    provider, False, None, error="local usage unavailable; awaiting scheduled refresh"
                )
            finally:
                self._cache_only = False
        codex_ok = snap.get("codex") and snap["codex"].available
        opus_ok = snap.get("claude") and snap["claude"].available
        agy_ok = snap.get("agy") and snap["agy"].available
        if forced == "codex":
            return ("codex" if codex_ok else None), snap
        if forced == "claude":
            return ("claude" if opus_ok else None), snap
        if forced == "agy":
            return ("agy" if agy_ok else None), snap
        if codex_ok:
            return "codex", snap
        if opus_ok:
            return "claude", snap
        return None, snap


def _pace_pcts(used: float, budget: float) -> tuple[str, str]:
    """`used` and `budget` at the fewest decimals (0..3) that keeps them apart, for the strict
    inequality of an over-pace window.

    Rounding both to whole percents printed a true `used > budget` as `used 8% > 8% budget`, which
    reads as a bug in the pacer rather than as what it was: 8.000 against a budget of 7.998, over by
    a few seconds of clock. Show enough precision that the relation the sentence states is visible in
    the numbers beside it."""
    for places in (0, 1, 2):
        u, b = f"{used:.{places}f}", f"{budget:.{places}f}"
        if u != b:
            return u, b
    return f"{used:.3f}", f"{budget:.3f}"


def _pace_reason(w: Window) -> str:
    """A soft pacing block: which window is holding us, how far into that window we are, the budget
    the curve allows THERE (so a custom --pace is observable), and the quota still in hand.

    The elapsed fraction is what makes the budget legible — `used 44% > 42% pace budget` is arbitrary
    until you know it is 62% of the way through the session window, and an operator comparing this
    against their own usage readout otherwise has no way to tell that the second number is a pace line
    and not a quota one. `at budget` and `ahead of pace` are different situations: the first is waiting
    for the budget line to rise, the second for usage to fall behind it again."""
    at_budget = w.status == STATUS_AT_BUDGET
    if w.used is None or w.budget is None:
        detail = ""
    else:
        # at-budget is exact equality by construction (see _classify_window), so it needs no widening.
        u, b = (f"{w.used:.0f}", f"{w.budget:.0f}") if at_budget else _pace_pcts(w.used, w.budget)
        where = "" if w.elapsed is None else f"{round(w.elapsed)}% elapsed: "
        detail = f" ({where}used {u}% {'=' if at_budget else '>'} {b}% pace budget)"
    left = "" if w.used is None else f", {max(0, round(100 - w.used))}% left"
    return f"{w.name} {'at budget' if at_budget else 'ahead of pace'}{detail}{left}"


def _window_reason(w: Window) -> str:
    """One window's blocking condition, phrased to follow its name. Prefers the specific diagnosis the
    reader recorded ("weekly limit missing from usage response", "session reset timestamp invalid",
    "no active window reported") over the generic fallback — an operator cannot act
    on "usage unknown", and the failures it used to cover need completely different responses."""
    if w.status == "exhausted":
        return f"{w.name} exhausted"
    return f"{w.name} {w.detail}" if w.detail else f"{w.name} usage unknown"


def _unavail_reason(prov: Provider) -> tuple[bool, str]:
    """Why an unavailable provider can't be used, and whether the block is *soft*.

    A soft block means there is real quota left and we're only pausing to pace the burn (over-pace) —
    distinct from a hard block where a window is exhausted, deliberately startup-blocked, missing or
    unreadable (all fail-closed). Returns (soft, reason)."""
    gating = prov.windows or []
    # Every hard condition is reported, and hard dominates a co-occurring over-pace window: we cannot
    # tell an unreadable window is not exhausted, so a partial payload (one window known and merely
    # ahead of pace, another unreadable) must NOT read as a soft pacing pause — under --ignore-quota
    # that would fire blind into a provider we can't confirm is up.
    hard = [w for w in gating if w.status in HARD_STATUSES]
    if hard:
        return False, "; ".join(_window_reason(w) for w in hard)
    paced = [w for w in gating if w.status in SOFT_STATUSES]
    if paced:
        return True, "; ".join(_pace_reason(w) for w in paced)
    return False, "unavailable"


def _glyph(mark: str, style: str, markup: bool) -> str:
    """A status mark, styled for a Rich console or bare for a plain stream. The same line is written
    once and shown twice — the dashboard renders it, the loop driver logs it — and `print()` has no idea
    what `[yellow]` means, so an unrendered line reads `claude [yellow]?[/] (...)` on every poll."""
    return f"[{style}]{mark}[/]" if markup else mark


def quota_line(snap: dict, *, markup: bool = True) -> str:
    """One-line quota summary from a {provider: Provider} snapshot. `markup=False` for any destination
    that is not a Rich console: log(), an on-disk log, a runtime-status detail."""
    parts = []
    for name in ("codex", "claude", "agy"):
        prov = snap.get(name)
        if prov is None:
            continue
        if prov.error:
            parts.append(f"{name} {_glyph('?', 'yellow', markup)} ({prov.error})")
        elif prov.available:
            detail = []
            if any(w.status == STATE_IDLE for w in prov.windows):
                for w in prov.windows:
                    if w.status == STATE_IDLE:
                        detail.append(f"{w.name} no active window reported")
                    elif w.used is not None and w.budget is not None:
                        used, budget = _pace_pcts(w.used, w.budget)
                        detail.append(f"{w.name} used {used}% < {budget}% pace budget")
            suffix = " (" + "; ".join(detail) + ")" if detail else ""
            parts.append(f"{name} {_glyph('✓', 'green', markup)} {prov.model}{suffix}")
        else:
            soft, why = _unavail_reason(prov)
            glyph = _glyph("~", "yellow", markup) if soft else _glyph("✗", "red", markup)
            parts.append(f"{name} {glyph} ({why})")
        if getattr(prov, "credential_scope", None):
            parts[-1] += f" ({prov.credential_scope})"
    if parts and any((os.environ.get(pace_env(provider)) or "").strip() for provider in PACE_PROVIDERS):
        curves = effective_pace_specs()
        parts.append("pace: " + ", ".join(f"{name} {curves[name]}" for name in PACE_PROVIDERS))
    return "   ".join(parts) if parts else "quota: (not checked)"
