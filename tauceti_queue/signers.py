"""Who may sign a scoreboard: the members of one team on the forge the pull request lives on.

A login means something only on the forge that issued it, so each forge lists its own team. The
Forgejo team is kept equal to the GitHub one by `forgejo_team_sync --github-team`, which matches
accounts through their GitHub sign-in. On GitHub the review Apps sign too: an App cannot join a team.

A spec is `@org/team` or a comma-separated login list (`admission_signers` in the configuration).
Either may end in ` since <instant>` (ISO-8601 with its offset): the rule begins then, and a board
last edited before that instant counts whoever posted it.
A listing that fails, or names nobody, raises `RequestDeferred`, which leaves the PR pending: reading
it as "no signed scoreboard" would withdraw every queued approval. Before a `since` instant the listing
cannot change a decision (every board counts whoever posted it), so there a failed listing counts every
board (`EVERYONE`; the `fallback` of `status`) and admission proceeds; from the instant on it defers. A failed refresh keeps the last
good set for `max_stale_seconds`; past that nothing is decided by it, and an approval already
recorded waits (`listed`) rather than being withdrawn. The team is asked at most once a minute,
whatever the answer. Each new cause of failure is logged once, and `status` puts the listing's state
and the last cause in the pollers' summaries (the service's /status).

On Forgejo the team is found in the organization's paginated team list, which Forgejo gives every
member of the organization; its team search would show an account that is not a site administrator
only the teams that account is on, organization owners included (routers/api/v1/org/team.go
`SearchTeam`). Forgejo lists a team's members only to the organization's owners, the team's own
members and site administrators (routers/api/v1/permissions/req_team_membership.go), so the queue's
Forgejo source account needs one of those roles and no other: an owner of the organization outside
the team, or a plain member of the team. A refused listing names that requirement. Whatever the
role, the source account never signs: `forgejo_signers` drops it from every listing.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from datetime import datetime
from urllib.parse import quote, urlencode

from runner import admission_policy as policy

from .github_adapter import RequestDeferred
from .store import dumps, loads

log = logging.getLogger(__name__)

# Both Apps already sign in policies that name them; an older pinned policy names neither.
GITHUB_APP_SIGNERS = frozenset(getattr(policy, "APP_SIGNERS", ())) | {
    "tauceti-review-bot[bot]",
    "tauceti-review-poster[bot]",
}
TEAM_RE = re.compile(r"@([A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)/([A-Za-z0-9._-]+)")
LOGIN_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?(?:\[bot\])?")


# In a signer set `since:<epoch seconds>` counts every board last edited before that instant, as in
# the review policy's sets (admission_policy.SINCE). No login has a colon.
SINCE = "since:"
# In a signer set, every board counts: the fallback before a rule begins (`Signers._fallback`).
EVERYONE = "*"
SINCE_RE = re.compile(r"(.*\S)\s+since\s+(\S+)")


def instant(text):
    """Epoch seconds of an ISO-8601 timestamp that names its offset; None for anything else."""
    try:
        at = datetime.fromisoformat(text.strip().replace("Z", "+00:00").replace("z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return at.timestamp() if at.tzinfo is not None else None


def since(spec):
    """`(signers, entries)`: the spec without its `since` clause, and what the clause adds to the
    signer set (nothing when there is none); ValueError for an instant without an offset."""
    clause = SINCE_RE.fullmatch((spec or "").strip())
    if not clause:
        return (spec or "").strip(), frozenset()
    start = instant(clause[2])
    if start is None:
        raise ValueError(f"`since` takes an ISO-8601 instant with its offset: {spec!r}")
    return clause[1], frozenset({f"{SINCE}{int(start)}"})


def parse_spec(spec):
    """`("team", org, name)` or `("logins", logins)`, whatever `since` clause follows; ValueError
    for anything else."""
    spec = since(spec)[0]
    team = TEAM_RE.fullmatch(spec)
    if team:
        return ("team", *team.groups())
    logins = tuple(s.strip() for s in spec.split(",") if s.strip())
    if spec.startswith("@") or not logins or not all(LOGIN_RE.fullmatch(s) for s in logins):
        raise ValueError(f"signers must be `@org/team` or a comma-separated login list: {spec!r}")
    return ("logins", logins)


def comment_author(comment):
    login = comment.get("author") or (comment.get("user") or {}).get("login") or ""
    return login.lower() if isinstance(login, str) else ""


def signed(comment, signers):
    """Does the signer set count this comment's board? A comment whose `updated_at` cannot be read
    was not shown to predate a `since` instant."""
    if EVERYONE in signers or comment_author(comment) in signers:
        return True
    starts = [int(s[len(SINCE) :]) for s in signers if s.startswith(SINCE) and s[len(SINCE) :].isdigit()]
    edited = instant(comment.get("updated_at")) if starts else None
    return edited is not None and edited < max(starts)


def signed_comments(comments, signers):
    """`comments` without the scoreboards `signers` does not count; every other comment is kept."""
    if signers is None:
        return comments
    return type(comments)(
        c for c in comments if policy.SCOREBOARD_MARKER not in (c.get("body") or "") or signed(c, signers)
    )


def evaluated_listing(work):
    """The listing (`Signers.named`) that decided an `admission_work` row's last evaluation."""
    return (loads(work["decision"], {}).get("evidence") or {}).get("signers")


class Signers:
    def __init__(
        self, fetch, *, label, extra=frozenset(), clock=time.time, refresh_seconds=600, max_stale_seconds=3600
    ):
        self._fetch, self.label, self._extra = fetch, label, frozenset(s.lower() for s in extra)
        self._clock, self._refresh, self._max_stale = clock, refresh_seconds, max_stale_seconds
        self._lock = threading.Lock()
        self._value = self._error = None
        self._fetched_at = self._attempted_at = float("-inf")
        starts = [int(s[len(SINCE) :]) for s in self._extra if s.startswith(SINCE) and s[len(SINCE) :].isdigit()]
        self._start = max(starts) if starts else None

    def _fallback(self, now):
        """Before the rule's `since` instant the set that decides without a listing: every board
        counts, as under any listing then. None from the instant on."""
        return self._extra | {EVERYONE} if self._start is not None and now < self._start else None

    def _deciding(self):
        """The set that decides now without asking: a listing within the age limit, else the
        fallback before the rule's instant, else None."""
        now = self._clock()
        if self._value is not None and now - self._fetched_at < self._max_stale:
            return self._value
        return self._fallback(now)

    @classmethod
    def unchecked(cls):
        """Every author signs: for tests that predate signers, never for a deployment."""
        signers = cls(lambda: (), label="unchecked")
        signers._unchecked = True
        return signers

    _unchecked = False

    def current(self):
        """The lowercased signer logins, or None when unchecked."""
        if self._unchecked:
            return None
        with self._lock:
            now = self._clock()
            usable = self._value is not None and now - self._fetched_at < self._max_stale
            if usable and now - self._fetched_at < self._refresh:
                return self._value
            if now - self._attempted_at < 60:
                if usable:
                    return self._value
                if self._fallback(now) is not None:
                    return self._fallback(now)
                raise RequestDeferred(
                    f"scoreboard signers {self.label} unavailable: {self._error}",
                    retry_at=self._attempted_at + 60,
                    resource="signers",
                )
            self._attempted_at = now
            try:
                logins = frozenset(s.lower() for s in self._fetch())
                if not logins:
                    raise ValueError("the listing names nobody")
            except Exception as error:  # noqa: BLE001 - any failure defers; the cause is in the message
                new_cause, self._error = str(error) != str(self._error), error
                if usable:
                    log.warning("signers %s: refresh failed, keeping the last listing: %s", self.label, error)
                    return self._value
                if self._fallback(self._clock()) is not None:  # the clock after the request
                    if new_cause:
                        log.warning(
                            "signers %s: cannot list; until the rule begins every board counts: %s", self.label, error
                        )
                    return self._fallback(self._clock())
                if new_cause:  # asked each minute: the PRs show the wait, the log each new cause once
                    log.warning("signers %s: cannot list, so admission waits: %s", self.label, error)
                raise RequestDeferred(
                    f"scoreboard signers {self.label} unavailable: {error}", retry_at=now + 60, resource="signers"
                ) from error
            if self._value is not None and logins | self._extra != self._value:
                log.info("signers %s changed", self.label)
            if self._error is not None:
                log.info("signers %s: listed again", self.label)
            self._value, self._fetched_at, self._error = logins | self._extra, now, None
            return self._value

    def status(self):
        """The listing's state for the admission summaries: whether it decides now (`listed`), when
        it last listed, and why the last attempt failed (None after a listing). Asks nothing."""
        if self._unchecked:
            return {"label": "unchecked", "listed": True}
        deciding = self._deciding()
        return {
            "label": self.label,
            "listed": deciding is not None,
            "listed_at": None if self._value is None else self._fetched_at,
            "error": None if self._error is None else str(self._error),
            # Deciding by the `since` entry alone: no listing stands, but the rule has not begun.
            "fallback": deciding is not None and deciding is not self._value,
            "starts_at": self._start,
        }

    def listed(self):
        """Is the last listing young enough to decide by? Asks nothing, so the controller may call
        it under its lock; `current` and `digest` do the asking."""
        return self._unchecked or self._deciding() is not None

    def named(self, logins):
        """The name of a listing `current` returned: equal names, equal signers."""
        if self._unchecked:
            return "unchecked"
        return hashlib.sha256(dumps({"label": self.label, "logins": sorted(logins or ())}).encode()).hexdigest()

    def stands(self, name):
        """Is `name` the last listing, and that listing young enough to decide by? An approval is
        acted on only while the listing it was evaluated under stands. Asks nothing, as `listed`."""
        if self._unchecked:
            return True
        deciding = self._deciding()
        return deciding is not None and name == self.named(deciding)

    def digest(self):
        """Names the current listing, refreshing it when due: a membership change re-evaluates every
        PR whether or not one is being evaluated, and a restart under unchanged membership none. An
        unlistable team keeps the name of its last listing, so its return re-evaluates nothing;
        meanwhile `stands` says the approvals made under that name are not to be acted on."""
        try:
            logins = self.current()
        except RequestDeferred:
            logins = self._value
        return self.named(logins)


def github_signers(spec, client, **kwargs):
    kind, *rest = parse_spec(spec)
    extra = GITHUB_APP_SIGNERS | since(spec)[1]
    if kind == "logins":
        logins = rest[0]
        return Signers(lambda: logins, label=",".join(logins), extra=extra, **kwargs)
    org, team = rest

    def fetch():
        return [row["login"] for row in client.paginate(f"orgs/{quote(org)}/teams/{quote(team)}/members")]

    return Signers(fetch, label=f"github:@{org}/{team}", extra=extra, **kwargs)


def forgejo_signers(spec, client, **kwargs):
    kind, *rest = parse_spec(spec)
    extra = since(spec)[1]
    if kind == "logins":
        logins = rest[0]
        return Signers(lambda: logins, label=",".join(logins), extra=extra, **kwargs)
    org, team = rest

    def pages(path):
        rows, page = [], 1
        while True:
            batch = client.request("GET", f"{path}?" + urlencode({"limit": 50, "page": page}))
            if not isinstance(batch, list):
                raise ValueError(f"malformed Forgejo page of {path}")
            if not batch:
                return rows
            rows.extend(batch)
            page += 1

    def refused(error, what, needs):
        """A refusal (403 or 404) named with the role it lacks; any other failure as it is."""
        status = getattr(error, "status", None)
        if status not in (403, 404):
            raise error
        raise ValueError(
            f"Forgejo refused the queue's source account {what} (HTTP {status}): {needs} (docs/queue/mixed-sources.md)"
        ) from error

    def fetch():
        try:
            teams = pages(f"orgs/{quote(org)}/teams")
        except Exception as error:  # noqa: BLE001 - refused() re-raises anything but a refusal
            refused(
                error, f"the teams of {org}", "it must be in that organization, and its token needs read:organization"
            )
        ids = [row["id"] for row in teams if isinstance(row, dict) and row.get("name") == team]
        if len(ids) != 1:
            raise ValueError(f"no single Forgejo team {org}/{team} among the organization's teams")
        try:
            members = pages(f"teams/{ids[0]}/members")
        except Exception as error:  # noqa: BLE001 - refused() re-raises anything but a refusal
            refused(
                error,
                f"the members of {org}/{team}",
                f"Forgejo lists them only to the owners of {org} and the members of {team}, so make the account "
                "an owner of the organization or a member of the team",
            )
        # The queue's own account never signs, though it may be on the team so as to list it.
        me = client.request("GET", "user")
        if not isinstance(me, dict) or not isinstance(me.get("login"), str) or not me["login"]:
            raise ValueError("cannot read the queue's own Forgejo account")

        def own(row):
            same_id = me.get("id") is not None and row.get("id") == me.get("id")
            return same_id or str(row.get("login", "")).lower() == me["login"].lower()

        return [row["login"] for row in members if not own(row)]

    return Signers(fetch, label=f"forgejo:@{org}/{team}", extra=extra, **kwargs)
