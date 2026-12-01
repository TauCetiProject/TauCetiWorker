"""Who may sign a scoreboard: the members of one team on the forge the pull request lives on.

A login means something only on the forge that issued it, so each forge lists its own team. The
Forgejo team is kept equal to the GitHub one by `forgejo_team_sync --github-team`, which matches
accounts through their GitHub sign-in. On GitHub the review Apps sign too: an App cannot join a team.

A spec is `@org/team` or a comma-separated login list (`admission_signers` in the configuration).
A listing that fails, or names nobody, raises `RequestDeferred`, which leaves the PR pending: reading
it as "no signed scoreboard" would withdraw every queued approval. A failed refresh keeps the last
good set for `max_stale_seconds`. The team is asked at most once a minute, whatever the answer.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from urllib.parse import quote, urlencode

from runner import admission_policy as policy

from .github_adapter import RequestDeferred
from .store import dumps

log = logging.getLogger(__name__)

# Both Apps already sign in policies that name them; an older pinned policy names neither.
GITHUB_APP_SIGNERS = frozenset(getattr(policy, "APP_SIGNERS", ())) | {
    "tauceti-review-bot[bot]",
    "tauceti-review-poster[bot]",
}
TEAM_RE = re.compile(r"@([A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)/([A-Za-z0-9._-]+)")
LOGIN_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?(?:\[bot\])?")


def parse_spec(spec):
    """`("team", org, name)` or `("logins", logins)`; ValueError for anything else."""
    spec = (spec or "").strip()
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


def signed_comments(comments, signers):
    """`comments` without the scoreboards a non-signer posted; every other comment is kept."""
    if signers is None:
        return comments
    return type(comments)(
        c for c in comments if policy.SCOREBOARD_MARKER not in (c.get("body") or "") or comment_author(c) in signers
    )


class Signers:
    def __init__(
        self, fetch, *, label, extra=frozenset(), clock=time.time, refresh_seconds=600, max_stale_seconds=3600
    ):
        self._fetch, self.label, self._extra = fetch, label, frozenset(s.lower() for s in extra)
        self._clock, self._refresh, self._max_stale = clock, refresh_seconds, max_stale_seconds
        self._lock = threading.Lock()
        self._value = self._error = None
        self._fetched_at = self._attempted_at = float("-inf")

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
                self._error = error
                if usable:
                    log.warning("signers %s: refresh failed, keeping the last listing: %s", self.label, error)
                    return self._value
                raise RequestDeferred(
                    f"scoreboard signers {self.label} unavailable: {error}", retry_at=now + 60, resource="signers"
                ) from error
            if self._value is not None and logins | self._extra != self._value:
                log.info("signers %s changed", self.label)
            self._value, self._fetched_at = logins | self._extra, now
            return self._value

    def digest(self):
        """Names the current listing, refreshing it when due: a membership change re-evaluates every
        PR whether or not one is being evaluated, and a restart under unchanged membership none. An
        unlistable team keeps the name of its last listing."""
        if self._unchecked:
            return "unchecked"
        try:
            logins = self.current()
        except RequestDeferred:
            logins = self._value
        return dumps({"label": self.label, "logins": sorted(logins or ())})


def github_signers(spec, client, **kwargs):
    kind, *rest = parse_spec(spec)
    if kind == "logins":
        logins = rest[0]
        return Signers(lambda: logins, label=",".join(logins), extra=GITHUB_APP_SIGNERS, **kwargs)
    org, team = rest

    def fetch():
        return [row["login"] for row in client.paginate(f"orgs/{quote(org)}/teams/{quote(team)}/members")]

    return Signers(fetch, label=f"github:@{org}/{team}", extra=GITHUB_APP_SIGNERS, **kwargs)


def forgejo_signers(spec, client, **kwargs):
    kind, *rest = parse_spec(spec)
    if kind == "logins":
        logins = rest[0]
        return Signers(lambda: logins, label=",".join(logins), **kwargs)
    org, team = rest

    def fetch():
        found = client.request("GET", f"orgs/{quote(org)}/teams/search?" + urlencode({"q": team}))
        rows = (found or {}).get("data") if isinstance(found, dict) else None
        ids = [row["id"] for row in rows or () if isinstance(row, dict) and row.get("name") == team]
        if len(ids) != 1:
            raise ValueError(f"no single Forgejo team {org}/{team}")
        logins, page = [], 1
        while True:
            batch = client.request("GET", f"teams/{ids[0]}/members?" + urlencode({"limit": 50, "page": page}))
            if not isinstance(batch, list):
                raise ValueError("malformed Forgejo team member page")
            if not batch:
                return logins
            logins.extend(row["login"] for row in batch)
            page += 1

    return Signers(fetch, label=f"forgejo:@{org}/{team}", **kwargs)
