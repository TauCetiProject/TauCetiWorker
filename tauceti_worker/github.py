"""tauceti_worker.github — the gh CLI wrapper: PR/issue queries, reactions, fork resolution, and
GitHub REST rate-limit handling."""

from __future__ import annotations

import contextlib
import functools
import hashlib
import http.client
import json
import os
import re
import shlex
import shutil
import ssl
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import github_transport as transport
from .config import AuthenticationWait, Die, Halted, log, one_line, reactions_enabled
from .constants import (
    _GH_PRIMARY_RE,
    _GH_SECONDARY_RE,
    _GH_TRANSIENT_RE,
    BACKOFF_BASE,
    BACKOFF_MAX,
    CLAIMS,
    CONTEST_CLAIM_EMOJI,
    CONTEST_CLAIM_TTL,
    FALLBACK_PACING,
    GH_SECONDARY_BASE,
    GH_TRANSIENT_BASE,
    GH_TRANSIENT_TRIES,
    IDENTITY_RECHECK_TTL,
    OPEN_PR_MAX_PAGES,
    OPEN_PR_PAGE,
    TAUCETI,
)
from .identity import ACCOUNT_HALT, IDENTITY_MISMATCH, INVALID_CREDENTIALS


def fallback():
    """Pace the direct reads that replace a state service read which just failed (see
    github_state.fallback); every other read goes out unpaced."""
    from .github_state import fallback as state_fallback

    return state_fallback()


def validate_github_account(value: str) -> str:
    """Validate a login before using it as a credential selector or subprocess argument."""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", value):
        raise ValueError("GitHub account must be a login of 1–39 letters, digits, or hyphens")
    return value


_SELECTION_BASE = "_TAUCETI_GITHUB_BASE_ENV"
# gh's configuration directory as the first selection saw it, before HOME isolation; a fresh lookup
# after a rejected credential reads the operator's stored logins there.
_GH_CONFIG_BASE = "_TAUCETI_GH_CONFIG_DIR"
_SELECTION_KEYS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_HOST",
    "GIT_ALLOW_PROTOCOL",
    "TAUCETI_GITHUB_ACCOUNT",
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
)


def unselected_github_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Undo process-local selection before spawning the shared manager or unrelated workers."""
    result = dict(os.environ if env is None else env)
    baseline = result.pop(_SELECTION_BASE, None)
    if baseline:
        original = json.loads(baseline)
        for key in list(result):
            if key in _SELECTION_KEYS or key.startswith("GIT_CONFIG_"):
                result.pop(key, None)
        result.update(original)
    # Persistent worker selection belongs to its spec, never the manager's launching shell.
    result.pop("TAUCETI_GITHUB_ACCOUNT", None)
    result.pop("_TAUCETI_PINNED_GITHUB_ACCOUNT", None)
    result.pop("_TAUCETI_PINNED_GITHUB_SCOPE", None)
    result.pop(_GH_CONFIG_BASE, None)
    return result


# GitHub answers a suspended account with 403 "Sorry. Your account was suspended." Rate limits, missing
# scopes, SSO enforcement and blocked repositories are also 403s, and none of them names an account state.
_ACCOUNT_STATE_RE = re.compile(r"\baccount\b[^\n]{0,40}\b(?:suspended|locked)\b", re.I)


def _identity_verdict(result) -> str | None:
    """Why a failed `/user` read will not succeed on an immediate retry, or None when it still might.

    INVALID_CREDENTIALS (HTTP 401) waits for a new credential; ACCOUNT_HALT halts the worker."""
    text = (result.stderr or "") + "\n" + (result.stdout or "")
    if _gh_rate_kind(text):
        return None
    statuses = {record.get("status") for record in getattr(result, "github_records", ())}
    if 401 in statuses or "HTTP 401" in text:
        return INVALID_CREDENTIALS
    if (403 in statuses or "HTTP 403" in text) and _ACCOUNT_STATE_RE.search(text):
        return ACCOUNT_HALT
    return None


def pin_github_account(
    account: str, *, wait_for_reset: bool = False, recheck: bool = False, fresh: bool = False
) -> str:
    """Select an account without changing gh's active login, before HOME isolation.

    Children reuse the parent's credential and verify its identity. A fresh worker prefers the
    named stored credential; a token-only/headless launch may supply GH_TOKEN/GITHUB_TOKEN instead.
    No credential is persisted, included in argv, or copied into worker configuration.

    `recheck` reuses a verification of the credential this process tree already verified for only
    IDENTITY_RECHECK_TTL seconds instead of an hour, and never any other credential's. A wrong
    login and a suspended or locked account raise `Halted`; a rejected credential (HTTP 401) raises
    `AuthenticationWait`; an unanswered recheck of the credential this process tree already verified
    returns that login. `fresh` looks the credential up again as a first selection would, ignoring
    the token this process pinned, so a credential fixed after a 401 is picked up.
    """
    try:
        validate_github_account(account)
    except ValueError as e:
        raise Die(f"--github-account: {e}") from None
    inherited = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    was_pinned = os.environ.get("_TAUCETI_PINNED_GITHUB_ACCOUNT", "").lower() == account.lower()
    pinned = was_pinned and not fresh
    if fresh and _SELECTION_BASE in os.environ:
        # The pinned GH_TOKEN was rejected; only a token the operator launched with may stand in.
        base = json.loads(os.environ[_SELECTION_BASE])
        inherited = base.get("GH_TOKEN") or base.get("GITHUB_TOKEN")
    token = inherited if pinned else None
    # Only the credential this process tree already verified may outlive an unanswered recheck.
    carried = recheck and pinned and os.environ.get("_TAUCETI_PINNED_GITHUB_SCOPE") == transport.scope()

    def unanswered() -> str:
        log(f"GitHub account {account}: identity recheck unanswered; continuing on this loop's verification")
        return os.environ["_TAUCETI_PINNED_GITHUB_ACCOUNT"]

    if _GH_CONFIG_BASE not in os.environ:
        xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
        os.environ[_GH_CONFIG_BASE] = os.environ.get("GH_CONFIG_DIR") or os.path.join(xdg, "gh")
    lookup_env = dict(os.environ)
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        lookup_env.pop(name, None)
    if fresh:
        lookup_env["GH_CONFIG_DIR"] = os.environ[_GH_CONFIG_BASE]
    try:
        if not token:
            credential = subprocess.run(
                ["gh", "auth", "token", "--hostname", "github.com", "--user", account],
                env=lookup_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            token = (credential.stdout or "").strip() if credential.returncode == 0 else None
            token = token or inherited
        if not token:
            raise Die(
                f"no GitHub credential for {account}; log that account in with `gh auth login --hostname github.com`"
            )
        env = {**os.environ, "GH_TOKEN": token, "GH_HOST": "github.com"}
        env.pop("GITHUB_TOKEN", None)
        waited = 0
        attempt = 0
        while True:
            attempts = []

            def verify(attempts=attempts):
                result = transport.execute(
                    ["gh", "api", "--hostname", "github.com", "user"],
                    env=env,
                    timeout=30,
                )
                attempts.append(result)
                if result.returncode == 0:
                    try:
                        user = json.loads(result.stdout)
                        validate_github_account(user["login"])
                        uid = user["id"]
                        if isinstance(uid, int) and not isinstance(uid, bool) and uid > 0:
                            return result.stdout
                    except (ValueError, TypeError, KeyError):
                        pass
                    result.returncode = 1
                    result.stderr = "invalid GitHub identity response"
                return None

            verified = transport.shared_read(
                ["identity", "github.com"],
                verify,
                ttl=(IDENTITY_RECHECK_TTL if carried else 0) if recheck else (3600 if pinned else 0),
                identity=transport.scope(env),
                immutable=True,
            )
            identity = attempts[-1] if attempts else subprocess.CompletedProcess([], 0, verified or "", "")
            if identity.returncode != 0 and _identity_verdict(identity):
                break
            if verified is None and transport.observed_budget(env).get("core", (1,))[0] == 0:
                identity.stderr = "API rate limit exceeded"
            if identity.returncode == 0 or carried:
                break
            error = (identity.stderr or "") + "\n" + (identity.stdout or "")
            kind = _gh_rate_kind(error)
            if kind == "primary" and wait_for_reset:
                from .runtime_status import report_runtime

                remaining = transport.observed_budget(env).get("core")
                nap = min(60, max(1, remaining[1] - int(time.time()) + 2)) if remaining else 60
                log(f"GitHub account {account}: REST exhausted; waiting {nap}s before verification")
                report_runtime(
                    "waiting-github",
                    detail="REST exhausted during account verification",
                    next_action_at=time.time() + nap,
                    phase=None,
                    failure_reason=None,
                )
                time.sleep(nap)
                continue
            if attempt == GH_TRANSIENT_TRIES:
                break
            if kind == "secondary":
                nap = _gh_secondary_wait(error, attempt)
            elif kind is None and _gh_transient(error):
                nap = GH_TRANSIENT_BASE << attempt
            else:
                break
            if waited + nap > 60:
                break
            log(f"GitHub account {account}: temporary verification failure; retrying in {nap}s")
            time.sleep(nap)
            waited += nap
            attempt += 1
    except (OSError, subprocess.TimeoutExpired):
        if carried:
            return unanswered()
        raise Die(
            f"could not authenticate GitHub account {account}; check gh installation, login, and connectivity"
        ) from None
    if identity.returncode != 0:
        # gh's stderr can contain credential material when debugging is enabled. Do not log it.
        reason = _identity_verdict(identity)
        if reason == INVALID_CREDENTIALS:
            raise AuthenticationWait(
                reason,
                f"GitHub rejected the credential for account {account} (HTTP 401); log in again",
                forge="github",
            )
        if reason == ACCOUNT_HALT:
            raise Halted(
                reason,
                f"GitHub reports the account behind {account}'s credential as suspended or locked (HTTP 403)",
                forge="github",
            )
        if carried:
            return unanswered()
        if _gh_rate_kind((identity.stderr or "") + "\n" + (identity.stdout or "")) == "primary":
            raise Die(f"GitHub API rate limit exceeded while verifying account {account}; waiting for the hourly reset")
        raise Die(f"could not verify GitHub account {account}; check its credential and GitHub connectivity")
    try:
        user = json.loads(identity.stdout)
        login, user_id = user["login"], user["id"]
        validate_github_account(login)
        if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0:
            raise ValueError("invalid GitHub user id")
    except (ValueError, TypeError, KeyError):
        raise Die(f"could not read the authenticated GitHub identity for {account}") from None
    if login.lower() != account.lower():
        raise Halted(
            IDENTITY_MISMATCH,
            f"requested GitHub account {account}, but the credential belongs to {login}; log in as {account}",
            forge="github",
        )
    if _SELECTION_BASE not in os.environ:
        os.environ[_SELECTION_BASE] = json.dumps(
            {key: value for key, value in os.environ.items() if key in _SELECTION_KEYS or key.startswith("GIT_CONFIG_")}
        )
    os.environ["GH_TOKEN"] = token
    os.environ.pop("GITHUB_TOKEN", None)
    os.environ["GH_HOST"] = "github.com"
    os.environ["TAUCETI_GITHUB_ACCOUNT"] = login
    os.environ["_TAUCETI_PINNED_GITHUB_ACCOUNT"] = login
    os.environ["_TAUCETI_PINNED_GITHUB_SCOPE"] = transport.scope()
    transport.register_principal(user_id, login)
    _pin_git_identity(login, user_id, configure_helper=not was_pinned)
    # These caches describe a credential, not a host or worker id. In particular the dashboard
    # must never retain a previous identity/fork after selecting an account in the same process.
    for cached in (me, ensure_fork, _resolve_claims_repo):
        cached.cache_clear()
    return login


def _pin_git_identity(login: str, user_id: int, *, configure_helper: bool) -> None:
    """Process-local HTTPS credentials and commit attribution; never edit global Git config."""
    for role in ("AUTHOR", "COMMITTER"):
        os.environ[f"GIT_{role}_NAME"] = login
        os.environ[f"GIT_{role}_EMAIL"] = f"{user_id}+{login}@users.noreply.github.com"
    # Git's environment allowlist overrides protocol.ssh.allow. Preserve its other restrictions.
    if "GIT_ALLOW_PROTOCOL" in os.environ:
        os.environ["GIT_ALLOW_PROTOCOL"] = ":".join(
            protocol for protocol in os.environ["GIT_ALLOW_PROTOCOL"].split(":") if protocol != "ssh"
        )
    if not configure_helper:
        return
    gh = shutil.which("gh")
    if not gh:
        raise Die("could not find gh to configure GitHub HTTPS credentials")
    try:
        count = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
        if count < 0:
            raise ValueError("negative count")
    except ValueError:
        raise Die("GIT_CONFIG_COUNT must be a non-negative integer") from None
    settings = (
        ("credential.https://github.com.helper", ""),  # clear other accounts' helpers
        ("credential.https://github.com.helper", f"!{shlex.quote(gh)} auth git-credential"),
        ("credential.https://github.com.username", login),
        ("protocol.ssh.allow", "never"),  # conflicting operator rewrites must not use an SSH key
        ("http.https://github.com/.extraHeader", ""),  # clear another account's Authorization header
        ("url.https://github.com/.insteadOf", "git@github.com:"),
        ("url.https://github.com/.insteadOf", "ssh://git@github.com/"),
    )
    for index, (key, value) in enumerate(settings, count):
        os.environ[f"GIT_CONFIG_KEY_{index}"] = key
        os.environ[f"GIT_CONFIG_VALUE_{index}"] = value
    os.environ["GIT_CONFIG_COUNT"] = str(count + len(settings))


def _source_actor():
    from .worker_sources import current

    source = current()
    if source is not None:
        actor = source.authenticated_actor()
        if actor is None:
            raise Die("the authenticated Forgejo actor is unavailable")
        return actor
    return None


def me() -> str:
    """Display login for the selected source; not a persisted native identity."""
    actor = _source_actor()
    return actor.login if actor is not None else _github_me()


def review_publisher() -> str:
    """Identity used by review scoreboards, rather than a display login."""
    actor = _source_actor()
    return actor.qualified_id if actor is not None else me()


@functools.lru_cache(maxsize=1)
def _github_me() -> str:
    """The GitHub login the worker is authenticated as (gh). Its PRs are the ones the worker tends
    (fix / fix-ci / rebase). Never hardcoded: whoever set up `gh auth` is who the worker acts as."""
    selected = os.environ.get("_TAUCETI_PINNED_GITHUB_ACCOUNT")
    if (
        selected
        and selected == os.environ.get("TAUCETI_GITHUB_ACCOUNT")
        and os.environ.get("_TAUCETI_PINNED_GITHUB_SCOPE") == transport.scope()
    ):
        return validate_github_account(selected)
    r = gh_run(["gh", "api", "graphql", "-f", "query=query{viewer{login}}", "--jq", ".data.viewer.login"])
    login = (r.stdout or "").strip()
    if r.returncode != 0 and _gh_rate_kind((r.stderr or "") + (r.stdout or "")):
        raise Die("GitHub API rate limit exhausted while resolving identity; waiting for reset")
    if r.returncode != 0 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", login):
        raise Die("could not determine the authenticated GitHub account (run `gh auth login`)")
    return login


me.cache_clear = _github_me.cache_clear
me.cache_info = _github_me.cache_info


# gh before 2.82.1 always asks GitHub for the retired Projects (classic) `projectCards` field, which
# now fails, so every `gh pr edit` fails, label-only edits included. A round on an older gh does its
# inference and then cannot update the PR it worked on (cli/cli#11983).
GH_MIN_VERSION = (2, 82, 1)
GH_INSTALL_URL = "https://github.com/cli/cli#installation"


def parse_gh_version(text: str) -> tuple[int, int, int] | None:
    """The release in `gh --version` output, or None for a dev build or unreadable output."""
    m = re.search(r"gh version (\d+)\.(\d+)\.(\d+)", text or "")
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def gh_version() -> tuple[int, int, int] | None:
    """The installed gh release, or None when unknown. Reads the real gh, never the worker's proxy."""
    gh = os.environ.get("TAUCETI_REAL_GH") or shutil.which("gh")
    if not gh:
        return None
    try:
        p = subprocess.run([gh, "--version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_gh_version(p.stdout) if p.returncode == 0 else None


def gh_too_old() -> tuple[int, int, int] | None:
    """The installed gh release when it is known and older than GH_MIN_VERSION, else None."""
    version = gh_version()
    return version if version is not None and version < GH_MIN_VERSION else None


def format_version(version: tuple[int, ...]) -> str:
    return ".".join(map(str, version))


def can_push(repo: str) -> bool | None:
    """Does the authenticated account have push (write) access to `repo`? `true`/`false` from GitHub's
    own `permissions.push`, or None when we can't tell (network/rate-limit/parse)."""

    from .worker_sources import current

    source = current()
    if source is not None:
        try:
            from tauceti_tools.forge import RepositoryRef

            source.validate_binding()
            return (
                source.api.repository(RepositoryRef(source.repository.forge, repo)).get("permissions", {}).get("push")
            )
        except Exception:
            return None

    def fetch():
        r = gh_run(["gh", "api", f"repos/{repo}", "--jq", ".permissions.push"])
        if r.returncode != 0:
            return None
        out = (r.stdout or "").strip()
        return True if out == "true" else False if out == "false" else None

    return transport.shared_read(["permissions", repo], fetch, ttl=300)


# The same instant as the queue's `admission_signers` default and TauCetiReview's `signers.DEFAULT`.
SIGNERS_DEFAULT = "@TauCetiProject/reviewers since 2026-12-17T17:00:00Z"


# In a signer set `since:<epoch seconds>` counts every board last edited before that instant, as in
# the review policy's and the queue's sets. No login has a colon.
SIGNED_SINCE = "since:"
_SINCE_RE = re.compile(r"(.*\S)\s+since\s+(\S+)")


def _instant(text) -> float | None:
    """Epoch seconds of an ISO-8601 timestamp that names its offset; None for anything else."""
    from datetime import datetime

    try:
        at = datetime.fromisoformat(text.strip().replace("Z", "+00:00").replace("z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return at.timestamp() if at.tzinfo is not None else None


def _signer_setting() -> tuple[str | None, int | None]:
    """`(signers, start)`: the setting without its `since` clause (None when every account signs),
    and the clause's instant in epoch seconds (None without one). A clause whose instant cannot be
    read is no clause: the signers then count alone, as the stricter reading."""
    spec = os.environ.get("TAUCETI_SCOREBOARD_SIGNERS", "").strip()
    if not spec:
        from tauceti_tools.project import active

        project = active()
        content = project.repository_ref("content").name if project is not None else TAUCETI
        spec = SIGNERS_DEFAULT if content.lower() == "taucetiproject/tauceti" else "*"
    clause = _SINCE_RE.fullmatch(spec)
    start = _instant(clause[2]) if clause else None
    spec = clause[1] if clause else spec
    return (None if spec == "*" else spec), (None if start is None else int(start))


def signer_spec() -> str | None:
    """Whose scoreboards the merge queue counts: `@org/team`, a comma-separated login list, or None
    when every account's do.

    `TAUCETI_SCOREBOARD_SIGNERS` means here what it means to TauCetiReview's gate: `*` restricts
    nobody, and unset or empty Tau Ceti uses `@TauCetiProject/reviewers` while any other configured
    project restricts nobody. A team or a login list may end in ` since <instant>`; until that
    instant every account's boards count, so this is None. The queue service reads its own
    `admission_signers` setting instead, so a host that overrides one must keep the other equal."""
    spec, start = _signer_setting()
    return None if start is not None and time.time() < start else spec


def board_signed(comment, signers) -> bool:
    """Does the signer set (signer_logins) count this comment's board? A signer's does, and under
    a `since` entry so does any board whose `updated_at` is before that instant."""
    if ((comment.get("user") or {}).get("login") or comment.get("author") or "").lower() in signers:
        return True
    starts = [
        int(s[len(SIGNED_SINCE) :]) for s in signers if s.startswith(SIGNED_SINCE) and s[len(SIGNED_SINCE) :].isdigit()
    ]
    edited = _instant(comment.get("updated_at")) if starts else None
    return edited is not None and edited < max(starts)


_MEMBERSHIP_RETRY_AT: dict = {}
_NATIVE_SIGNERS: dict = {}


def _native(source):
    """The Forgejo source a review would be published on, or None for GitHub. Without `source` it
    is the one the round is bound to (worker_sources.bound), activated or not yet."""
    if source is None:
        from .worker_sources import bound

        source = bound()
    return source if getattr(source, "direct_source", False) is True else None


class TeamUnseen(Exception):
    """The organization's team list, which Forgejo gives every member of the organization
    (routers/api/v1/api.go, `orgs/{org}/teams`), has no team of that name: it was renamed or
    removed, or the setting names another. `until` is when to ask again."""

    def __init__(self, message, until):
        super().__init__(message)
        self.until = until


class _Unseen:
    """scoreboard_membership's answer when the Forgejo team was not found (TeamUnseen): no review,
    as for a non-member, but reported as what it is. False in a test, unequal to True and None."""

    def __bool__(self):
        return False

    def __repr__(self):
        return "UNSEEN"


UNSEEN = _Unseen()


def _unanswered_path(source, spec):
    from .budget import budget_dir

    name = hashlib.sha256(f"{source.cache_namespace}\0{spec}".encode()).hexdigest()[:32]
    return budget_dir() / "review-team-unanswered" / f"{name}.json"


def _unanswered_record(source, spec):
    """The host's record of the last listings of the team that this credential could not make:
    `{"count", "until", "problem", "status", "unseen"}` (`unseen` when the team was not found, else
    `status` is the HTTP refusal), or None. An unreadable or implausible record is none."""
    try:
        record = json.loads(_unanswered_path(source, spec).read_text())
        count, until, unseen = record["count"], float(record["until"]), record["unseen"] is True
        problem, status = str(record["problem"]), int(record["status"])
    except (OSError, ValueError, TypeError, KeyError):
        return None
    if not isinstance(count, int) or count < 1 or until > time.time() + BACKOFF_MAX + 60:
        return None
    return {"count": count, "until": until, "problem": problem, "status": status, "unseen": unseen}


def _unanswered_backoff(count):
    """Seconds until the team is listed again after `count` listings in a row that this account
    could not make: the worker loop's escalating no-progress backoff (loop.py), so a minute, then
    doubling to its cap."""
    return min(BACKOFF_BASE * (1 << min(count, 5)), BACKOFF_MAX)


def _native_signers(source, spec) -> frozenset[str]:
    """The lowercased signer logins on a Forgejo source: the listed logins, or the members of its
    own team of that name. A login means something only on the forge that issued it, and no App
    signs there.

    The team is found in the organization's paginated team list, which Forgejo gives every member of
    the organization; its search shows an account that is not a site administrator only the teams
    that account is on (routers/api/v1/org/team.go `SearchTeam`). Forgejo lists a team's members only
    to the organization's owners, the team's own members and site administrators
    (routers/api/v1/permissions/req_team_membership.go). A refusal (403 or 404: an account outside
    the organization, a token without `read:organization`, or an organization member outside the
    team) or a team missing from the list means this account cannot be shown to sign. The host then
    lists again only after `_unanswered_backoff`, which grows while the answer stays the same; a
    listing forgets it. A listing is kept for fifteen minutes, any other failure for one."""
    from urllib.parse import quote

    from tauceti_tools.forge import ForgeError

    from .runtime_status import atomic_json

    if not spec.startswith("@"):
        return frozenset(s.strip().lower() for s in spec.split(",") if s.strip())
    org, _, team = spec[1:].partition("/")
    key = (source.cache_namespace, spec)
    until, logins, problem, status, unseen = _NATIVE_SIGNERS.get(key, (0, None, "", 0, False))
    if time.time() >= until:
        record = _unanswered_record(source, spec)
        if record is not None and time.time() < record["until"]:
            until, logins, problem = record["until"], None, record["problem"]
            status, unseen = record["status"], record["unseen"]
        else:
            try:
                try:
                    teams = source.api.collection(f"orgs/{quote(org)}/teams")
                except ForgeError as error:
                    if error.status not in (403, 404):
                        raise
                    raise ForgeError(
                        f"Forgejo refused this account the teams of {org}: it is not in the organization, or "
                        "its token lacks the read:organization scope",
                        status=error.status,
                    ) from error
                ids = [row.get("id") for row in teams if isinstance(row, dict) and row.get("name") == team]
                if not ids:
                    raise TeamUnseen(f"{org} lists no team {team}", 0)
                if len(ids) != 1:
                    raise ForgeError(f"no single Forgejo team {org}/{team}")
                try:
                    rows = source.api.collection(f"teams/{ids[0]}/members")
                except ForgeError as error:
                    if error.status not in (403, 404):
                        raise
                    raise ForgeError(
                        f"Forgejo lists the members of {org}/{team} only to them and the organization's owners",
                        status=error.status,
                    ) from error
                logins = frozenset(row["login"].lower() for row in rows)
                if record is not None:
                    _unanswered_path(source, spec).unlink(missing_ok=True)
                if not logins:
                    raise ForgeError(f"the listing of {org}/{team} names nobody")
                until, problem, status, unseen = time.time() + 900, "", 0, False
            except (TeamUnseen, ForgeError, KeyError, TypeError, AttributeError) as error:
                logins, problem = None, str(error) or type(error).__name__
                status, unseen = getattr(error, "status", 0), isinstance(error, TeamUnseen)
                if unseen or status in (403, 404):
                    count = (record or {}).get("count", 0) + 1
                    until = time.time() + _unanswered_backoff(count)
                    with contextlib.suppress(OSError):
                        atomic_json(
                            _unanswered_path(source, spec),
                            {"count": count, "until": until, "problem": problem, "status": status, "unseen": unseen},
                            durable=False,
                        )
                else:
                    until = time.time() + 60
        _NATIVE_SIGNERS[key] = (until, logins, problem, status, unseen)
    if logins is None:
        raise TeamUnseen(problem, until) if unseen else ForgeError(problem, status=status)
    return logins


def _native_membership(source, spec):
    from tauceti_tools.forge import ForgeError

    where = source.repository.forge.url
    actor = source.authenticated_actor()
    if actor is None:
        log(f"review: skipped on {where}; its worker identity is unavailable")
        return None

    def again():
        wait = _NATIVE_SIGNERS.get((source.cache_namespace, spec), (0,))[0] - time.time()
        return f"listed again in about {max(1, round(wait / 60))} min"

    try:
        member = actor.login.lower() in _native_signers(source, spec)
    except TeamUnseen as error:
        log(
            f"review: not reviewing on {where} this round; {actor.login} cannot see {spec} there: "
            f"{one_line(str(error))} (the team may have another name); {again()}"
        )
        return UNSEEN
    except ForgeError as error:
        if error.status not in (403, 404):
            log(f"review: skipped on {where} for now; cannot list {spec} there ({one_line(str(error))})")
            return None
        log(
            f"review: skipped on {where}; {actor.login} may not list {spec} there (HTTP {error.status}): "
            f"{one_line(str(error))}; {again()}"
        )
        return False
    if not member:
        log(
            f"review: skipped on {where}; {actor.login} is not a member of {spec} there, whose reviews "
            "are the only ones that count"
        )
    return member


def scoreboard_membership(source=None):
    """Does the account this worker publishes as sign scoreboards on `source` (a Forgejo source, or
    GitHub; by default the forge the round is bound to)? Each forge is asked about its own account
    and its own team. None when the forge did not say: only an answer (a member, or a refusal) is
    kept for fifteen minutes, and a failed read is asked again after a minute. UNSEEN (false) when
    the Forgejo organization lists no such team: no review, listed again with backoff."""
    spec = signer_spec()
    if spec is None:
        return True
    native = _native(source)
    if native is not None:
        return _native_membership(native, spec)
    try:
        login = _github_me()
    except Die as error:
        log(f"review: skipped; no GitHub account to check against {spec} ({one_line(str(error))})")
        return None
    if not spec.startswith("@"):
        return login.lower() in {s.strip().lower() for s in spec.split(",")}
    org, _, team = spec[1:].partition("/")

    def fetch():
        r = gh_run(["gh", "api", f"orgs/{org}/teams/{team}/memberships/{login}", "--jq", ".state"])
        if r.returncode and "HTTP 404" not in (r.stderr or ""):
            raise RuntimeError(one_line(r.stderr or "") or "the membership read failed")
        member = r.returncode == 0 and (r.stdout or "").strip() == "active"
        if not member:
            log(f"review: skipped; {login} is not a member of {spec}, whose reviews are the only ones that count")
        return member

    key = (spec, login)
    if time.time() < _MEMBERSHIP_RETRY_AT.get(key, 0):
        return None
    try:
        return transport.shared_read(["scoreboard-signers", spec, login], fetch, ttl=900)
    except Exception as error:  # noqa: BLE001 - a rate limit or an outage is not an answer
        _MEMBERSHIP_RETRY_AT[key] = time.time() + 60
        log(f"review: skipped for now; cannot read {login}'s membership of {spec} ({one_line(str(error))})")
        return None


def signs_scoreboards(source=None) -> bool:
    """Only signers' reviews count toward merging, so every other worker leaves the Review phase
    out on that forge. An unreadable membership also reads as no: the cost is a review skipped
    until the forge answers, never one the queue ignores."""
    return scoreboard_membership(source) is True


# The review Apps sign wherever a team does: an App cannot join a team.
APP_SIGNERS = frozenset({"tauceti-review-bot[bot]", "tauceti-review-poster[bot]"})


def signer_logins(source=None) -> frozenset[str] | None:
    """The lowercased logins whose scoreboards count on `source` (as for scoreboard_membership), or
    None when everyone's do or this account cannot list the team (only its members can see it)."""
    spec = signer_spec()
    if spec is None:
        return None
    start = _signer_setting()[1]
    since = frozenset() if start is None else frozenset({f"{SIGNED_SINCE}{start}"})
    native = _native(source)
    if native is not None:
        try:
            return _native_signers(native, spec) | since
        except Exception:  # noqa: BLE001 - as below: an unlistable team leaves every board readable
            return None
    if not spec.startswith("@"):
        return frozenset(s.strip().lower() for s in spec.split(",") if s.strip()) | APP_SIGNERS | since
    org, _, team = spec[1:].partition("/")

    def fetch():
        r = gh_run(["gh", "api", "--paginate", f"orgs/{org}/teams/{team}/members?per_page=100", "--jq", ".[].login"])
        logins = sorted({line.strip().lower() for line in (r.stdout or "").splitlines() if line.strip()})
        if r.returncode != 0 or not logins:
            raise RuntimeError(f"cannot list {spec}")
        return logins

    try:
        return frozenset(transport.shared_read(["scoreboard-signer-list", spec], fetch, ttl=900)) | APP_SIGNERS | since
    except Exception:  # noqa: BLE001 - an unlistable team leaves every board readable, as before
        return None


# GitHub rejects any push that creates or changes a file under .github/workflows/ unless the
# credential holds the `workflow` OAuth scope. Merging main into a PR branch carries main's workflow
# edits, so without it a conflict or fix round builds and checks its work, then cannot publish it.
WORKFLOW_SCOPE_REFRESH = "gh auth refresh --hostname github.com --scopes workflow"


def parse_oauth_scopes(response: str) -> frozenset[str] | None:
    """The `X-OAuth-Scopes` header of an `gh api --include` response, or None when it is absent."""
    for line in response.splitlines():
        if not line.strip():
            break  # end of the headers
        name, sep, value = line.partition(":")
        if sep and name.strip().lower() == "x-oauth-scopes":
            return frozenset(s.strip() for s in value.split(",") if s.strip())
    return None


def token_scopes() -> frozenset[str] | None:
    """Classic OAuth scopes GitHub reports for the active credential, or None when unknown.

    Unknown covers a failed read and tokens that carry permissions instead of scopes (fine-grained
    PATs, App tokens), which GitHub reports no scope list for. Callers must never treat None as
    missing. Forgejo sources have no OAuth scopes, so they are always unknown."""
    from .worker_sources import current

    if current() is not None:
        return None

    def fetch():
        try:
            r = gh_run(["gh", "api", "--include", "user"])
        except (OSError, subprocess.SubprocessError):
            return None  # gh missing or not executable: unknown, as documented
        if r.returncode != 0:
            return None  # A failed read is never shared.
        scopes = parse_oauth_scopes(r.stdout or "")
        return {"scopes": None if scopes is None else sorted(scopes)}

    # A credential's scopes change only when it is reissued, which changes the shared key, so
    # every round on the host need not ask again.
    value = transport.stable_read(["token_scopes"], fetch, ttl=TOKEN_SCOPES_TTL)
    if not isinstance(value, dict) or value.get("scopes") is None:
        return None
    return frozenset(value["scopes"])


TOKEN_SCOPES_TTL = 3600  # Seconds one credential's OAuth scopes are shared on the host.


def workflow_scope_missing() -> bool:
    """True only when GitHub reports this credential's scopes and `workflow` is not among them."""
    scopes = token_scopes()
    return scopes is not None and "workflow" not in scopes


def claims_repo() -> str:
    """Where this worker publishes its cooperative claim leases (`refs/tauceti-claims/<key>`).

    `$CLAIM_REPO` overrides everything, verbatim: that is how a fleet pins one namespace of its own
    (`CLAIM_REPO=<you>/TauCeti` in every container) without asking anyone for access. It is read on
    every call rather than cached, so a worker can be repointed without a restart. Everything else is
    resolved once per process (two API calls at most) by `_resolve_claims_repo`."""
    return os.environ.get("CLAIM_REPO", "").strip() or _resolve_claims_repo()


@functools.lru_cache(maxsize=1)
def _resolve_claims_repo() -> str:
    """The claim namespace this account can actually push to: CLAIMS if it has been granted, else the
    contributor's own fork.

    Canonical is deliberately not a candidate. Nobody outside the org can push there, and a claim repo
    you cannot push to is worse than no claim at all: every `acquire` errors, and every claimed task
    (repairs, reviews, authoring, progress) defers until the namespace becomes writable. The fork
    always works, so a brand-new operator de-duplicates within their own fleet on day one; CLAIMS then widens that to
    every operator, and is granted automatically on their first merged PR.

    `can_push` returning None (network, rate limit, or a private CLAIMS we cannot see) picks the fork:
    guessing "shared" and being wrong costs a failed claim on every task for the rest of the round,
    while the fork is right whenever we can tell at all."""
    if shared_claims_granted():
        log(f"claims: {CLAIMS} (shared namespace — de-duplicating against every operator)")
        return CLAIMS
    try:
        fork = ensure_fork()
    except Die as e:
        # Never fail a round over the lookup itself. Naming a repo we cannot push to leaves `acquire`
        # erroring, which defers each claimed task until the namespace becomes writable.
        log(f"claims: no writable claim namespace ({e}) — claimed work will defer until one is")
        return CLAIMS
    log(
        f"claims: {fork} (your fork — de-duplicating within your own fleet; the shared namespace "
        f"{CLAIMS} opens on your first merged {TAUCETI} PR)"
    )
    return fork


def shared_claims_granted() -> bool:
    """Can this account push to the shared claim namespace? Accepts a pending invitation first, so an
    operator whose grant landed between rounds does not have to do anything by hand."""
    if not CLAIMS:
        return False
    if can_push(CLAIMS) is True:
        return True
    return accept_claims_invitation() and can_push(CLAIMS) is True


def accept_claims_invitation() -> bool:
    """Accept a pending collaborator invitation to CLAIMS, and to nothing else. True if one was accepted.

    Access to the shared namespace is granted automatically, but GitHub grants it as an *invitation*:
    left unaccepted it sits in the operator's email while their workers keep colliding, and repository
    invitations expire after seven days. So the worker accepts its own. The `full_name` match is exact
    and no other invitation is ever touched — this must not become an "accept whatever GitHub offers"
    button. Best-effort: any failure just means we fall through to the fork."""
    jq = f'[.[] | select(.repository.full_name == "{CLAIMS}") | .id] | first // empty'
    p = gh_run(["gh", "api", "/user/repository_invitations", "--jq", jq])
    invitation = (p.stdout or "").strip()
    if p.returncode != 0 or not invitation:
        return False
    accepted = gh_run(["gh", "api", "-X", "PATCH", f"/user/repository_invitations/{invitation}"])
    if accepted.returncode != 0:
        log(f"claims: could not accept the invitation to {CLAIMS} ({(accepted.stderr or '').strip()})")
        return False
    log(f"claims: accepted the collaborator invitation to {CLAIMS}")
    return True


def _find_fork() -> str | None:
    """The authed user's fork of TAUCETI, resolved by PARENT (not by name, so a same-named non-fork is
    never mistaken for it): the first owned fork whose parent is TAUCETI, as `owner/repo`, or None."""
    r = gh_run(["gh", "repo", "list", "--fork", "--limit", "200", "--json", "nameWithOwner,parent"])
    if r.returncode != 0:
        return None
    try:
        for repo in json.loads(r.stdout or "[]"):
            parent = repo.get("parent") or {}
            owner = (parent.get("owner") or {}).get("login") or ""
            full = f"{owner}/{parent.get('name') or ''}"
            if full.lower() == TAUCETI.lower():
                return repo.get("nameWithOwner")
    except (ValueError, json.JSONDecodeError):
        return None
    return None


def ensure_fork() -> str:
    """The contributor's own fork of TAUCETI (`owner/repo`), creating it if absent. The worker pushes
    authored branches here and opens PRs from it, so it never needs write access to canonical. Fails
    closed if the resolved fork can't be pushed to (e.g. a token scoped only to the base repo)."""
    from .worker_sources import current

    return _source_fork(current())


@functools.lru_cache(maxsize=4)
def _source_fork(source) -> str:
    # Keyed by the selected source: a round can resolve its GitHub claim fork and its native fork.
    if source is not None:
        return source.writable_repository().name

    fork = _resolve_fork()
    if can_push(fork) is False:  # explicit denial only; None (couldn't tell) fails open
        raise Die(
            f"resolved your fork {fork}, but this `gh` account cannot push to it. Use a `gh auth` that can "
            f"push to your fork (a token scoped only to {TAUCETI} is not enough), or set TAUCETI_FORK."
        )
    return fork


ensure_fork.cache_clear = _source_fork.cache_clear


def _resolve_fork() -> str:
    """Locate (or create) the fork. `$TAUCETI_FORK=<owner/repo>` overrides (escape hatch; also for a fork
    under a non-default name/org). Otherwise resolve the existing fork by parent; if none, `gh repo fork`
    and poll until GitHub surfaces it (fork creation is async; a concurrent same-account worker may win
    the create — the re-query then finds it). Fails closed if a non-fork repo squats the fork's name."""
    override = os.environ.get("TAUCETI_FORK", "").strip()
    if override:
        return override
    found = _find_fork()
    if found:
        return found
    gh_run(["gh", "repo", "fork", TAUCETI, "--clone=false"])
    name = TAUCETI.split("/", 1)[1]
    for attempt in range(8):
        found = _find_fork()
        if found:
            return found
        clash = gh_run(["gh", "api", f"repos/{me()}/{name}", "--jq", ".fork"])
        if clash.returncode == 0 and clash.stdout.strip() == "false":
            raise Die(
                f"you already own {me()}/{name}, which is NOT a fork of {TAUCETI} — rename it, or set "
                f"TAUCETI_FORK=<owner/repo> to your fork of {TAUCETI}."
            )
        time.sleep(2 * (attempt + 1))
    raise Die(f"could not create or find your fork of {TAUCETI} via `gh repo fork` (check `gh auth status`).")


# ============================================================================
# run() — subprocess helpers. close_fds=True (Python default) means children never
# inherit the round.lock fd (the old shell worker needed a hand-managed `9>&-` for this).
# ============================================================================


class GitHubError(Exception):
    """A `gh` call failed (distinct from 'ran fine, returned no rows')."""


def run(
    argv: list[str],
    *,
    cwd: Path | None = None,
    env: dict | None = None,
    capture: bool = True,
    check: bool = False,
    input_text: str | None = None,
) -> subprocess.CompletedProcess:
    if argv and Path(argv[0]).name == "gh" and capture:
        p = transport.execute(argv, cwd=str(cwd) if cwd else None, env=env, input=input_text)
        if check:
            p.check_returncode()
        return p
    return subprocess.run(
        argv,
        cwd=str(cwd) if cwd else None,
        env=env,
        text=True,
        capture_output=capture,
        input=input_text,
        check=check,
    )


def _parse_iso8601(s: str | None) -> int | None:
    """ISO 8601 (e.g. GitHub's '2026-06-19T08:03:48Z') → epoch seconds, or None on a bad value."""
    if not s:
        return None
    try:
        from datetime import datetime

        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    except (ValueError, TypeError):
        return None


# ============================================================================
# GitHub REST rate limits. A 403 mid-round wastes the agent's work, so we wait the limit out and retry
# rather than failing the round (see GH_* constants). gh prints the limit kind on stdout/stderr.
# Two kinds, handled differently:
#  - SECONDARY ("abuse") limits clear after a short, unspecified cooldown → wait IN PLACE and retry
#    until it clears; only the round's hard cap (TAUCETI_ROUND_TIMEOUT) bounds the wait.
#  - PRIMARY limits clear only at the hourly bucket reset → too long to wait under the round cap, so
#    surface immediately and let the loop preflight (cmd_loop, no hard cap) wait the reset out before
#    relaunching. (GitHub buckets core and graphql resets independently; the preflight watches both.)
# ============================================================================


def _gh_rate_kind(text: str) -> str | None:
    """Classify a failed `gh` call from its combined stdout+stderr: 'secondary' | 'primary' | None.
    Secondary first — its message also contains 'rate limit', so the primary regex would match it too."""
    if _GH_SECONDARY_RE.search(text):
        return "secondary"
    if _GH_PRIMARY_RE.search(text):
        return "primary"
    return None


_GH_READ_VERBS = frozenset({"list", "view", "status", "checks", "diff", "search"})


def _gh_transient(text: str) -> bool:
    """Whether a failed `gh` call reads as the transport or the server giving out, rather than as an
    answer about our request (see _GH_TRANSIENT_RE)."""
    return bool(_GH_TRANSIENT_RE.search(text))


def _gh_read_only(argv: list[str]) -> bool:
    """Whether this invocation only READS.

    A transient failure is ambiguous in a way a rate limit is not: a rejected request certainly did not
    run, but a 504 may mean GitHub applied the change and lost the response on the way back. Retrying a
    read costs a duplicate query; retrying `issue create` or `api -X PATCH` costs a duplicate issue or a
    change applied twice. So only reads are retried, decided from the command line rather than from a
    flag each caller could forget to pass."""
    return transport.proxy_readonly([a for a in argv[1:] if a])


def github_budget() -> dict | None:
    """Per-bucket (remaining, reset_epoch) from GitHub's rate_limit endpoint, keyed 'core' and 'graphql'
    — the two buckets a round spends (REST and the progress-guard GraphQL query). That endpoint is itself
    exempt from the budget, so probing it is free. None on any read failure (caller proceeds rather than
    block on a flaky probe)."""
    p = run(
        [
            "gh",
            "api",
            "rate_limit",
            "--jq",
            "{core:[.resources.core.remaining,.resources.core.reset],"
            "graphql:[.resources.graphql.remaining,.resources.graphql.reset]}",
        ]
    )
    if p.returncode != 0:
        return transport.observed_budget() or None
    try:
        d = json.loads(p.stdout)
        budget = {k: (int(v[0]), int(v[1])) for k, v in d.items()}
        for resource, observed in transport.observed_budget().items():
            # /rate_limit has returned optimistic values during actual REST exhaustion.
            if resource not in budget or observed[0] < budget[resource][0]:
                budget[resource] = observed
        return budget
    except (ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError):
        return transport.observed_budget() or None


def _gh_secondary_wait(text: str, attempt: int) -> int:
    """Seconds to wait before retrying a SECONDARY-limited `gh` call: honor a Retry-After if gh echoed
    one, else exponential from GH_SECONDARY_BASE. >= 1s."""
    ra = _parse_retry_after(_gh_retry_after(text))
    nap = int(ra) if ra is not None else GH_SECONDARY_BASE * (1 << min(attempt, 4))
    return max(1, nap)


def _gh_retry_after(text: str) -> str | None:
    """gh occasionally echoes a `Retry-After: N` line for a secondary limit. Pull the value if present."""
    m = re.search(r"retry[- ]after:?\s*(\d+)", text, re.I)
    return m.group(1) if m else None


def gh_run(argv: list[str], *, cwd: Path | None = None, max_wait: int | None = None) -> subprocess.CompletedProcess:
    """Run a `gh` command, waiting out a SECONDARY GitHub rate limit IN PLACE and retrying so the limit
    costs a pause, not a discarded round (``max_wait`` optionally bounds the total wait). A PRIMARY
    (hourly) limit is surfaced immediately — waiting an hour inside a round under the 90-min cap would
    just be SIGKILLed; the loop preflight waits that reset out instead.

    A TRANSIENT failure of a READ (a 5xx, a truncated body, a dropped connection) is retried a few
    seconds later, up to GH_TRANSIENT_TRIES times. Any other failure is returned unchanged for the
    caller to handle as before."""
    from .worker_sources import current

    source = current()
    if source is not None:
        from .source_cli import execute

        return execute(argv[1:] if argv[0] == "gh" else argv, source, cwd=cwd)
    waited = 0
    attempt = 0
    tries = 0
    paced = 0
    began = time.time()
    while True:
        with transport.latched_pacing() if paced else contextlib.nullcontext():
            p = run(argv, cwd=cwd)
        if paced and FALLBACK_PACING not in (p.stderr or ""):
            # The paced read was finally sent: its earlier refusals are not a pause of this stage.
            transport.clear_block("fallback", began)
        if p.returncode == 0:
            return p
        text = (p.stderr or "") + "\n" + (p.stdout or "")
        if FALLBACK_PACING in text:
            # This host's own pacing of reads that replace a failing state service: a short local
            # wait, not GitHub's hourly limit, so the round keeps its work and asks again.
            nap = _gh_secondary_wait(text, 0)
            if (
                paced >= GH_TRANSIENT_TRIES
                or not transport.retry_reads()
                or (max_wait is not None and waited + nap > max_wait)
            ):
                return p
            log(f"gh: fallback read pacing; retrying in {nap}s ({' '.join(argv[1:3])})")
            time.sleep(nap)
            waited += nap
            paced += 1
            continue
        kind = _gh_rate_kind(text)
        if kind is None:
            if not (_gh_transient(text) and _gh_read_only(argv)) or tries >= GH_TRANSIENT_TRIES:
                return p
            nap = GH_TRANSIENT_BASE << tries
            if max_wait is not None and waited + nap > max_wait:
                return p
            log(f"gh: {one_line(text, 120)} — transient, retrying in {nap}s ({' '.join(argv[1:3])})")
            time.sleep(nap)
            waited += nap
            tries += 1
            continue
        if kind == "primary":
            log(
                "gh: primary rate limit — surfacing so the round backs off and the loop preflight "
                "waits out the hourly reset (waiting in-round would exceed the round timeout)"
            )
            return p
        if not _gh_read_only(argv) and not getattr(p, "github_retry_safe", False):
            log(
                "gh: secondary rate limit after an ambiguous write — preserving the error without replaying the command"
            )
            return p
        nap = _gh_secondary_wait(text, attempt)
        if max_wait is not None and waited + nap > max_wait:
            log(
                f"gh: secondary rate limit, but the in-round wait budget is spent ({waited}s) — "
                f"surfacing the error so the round backs off"
            )
            return p
        log(f"gh: secondary rate limit — waiting {nap}s for it to clear, then retrying ({' '.join(argv[1:3])})")
        time.sleep(nap)
        waited += nap
        attempt += 1


# ============================================================================
# GitHub — every gh wrapper. JSON via `gh ... --json` + stdlib json (no jq).
# ============================================================================


# The survey's open-PR page. Only the fields PRInfo reads, and for the head's status ONLY the commit
# status contexts — never a check run. That distinction is load-bearing and predates this query: a
# check-run reflects a job's outcome and can go red on an infra hiccup while the authoritative `build`
# status is green (see PRInfo.from_json). `statusCheckRollup` mixes both and costs an order of
# magnitude more; `commits(last:1)` is the head, whose status is the one that gates the PR.
_OPEN_PRS_QUERY = """query($owner:String!,$repo:String!,$n:Int!,$cursor:String){
  repository(owner:$owner,name:$repo){
    pullRequests(states:OPEN,first:$n,after:$cursor,orderBy:{field:CREATED_AT,direction:ASC}){
      pageInfo{hasNextPage endCursor}
      nodes{
        number title body isDraft mergeable updatedAt headRefOid headRefName baseRefName
        headRepositoryOwner{login} headRepository{name}
        author{login __typename}
        labels(first:50){totalCount nodes{name}}
        commits(last:1){nodes{commit{status{contexts{context state createdAt}}}}}
      }
    }
  }
}"""


# An update moves a pull request to the end, ahead of every cursor, so the cursor skips none.
_CLOSED_PRS_QUERY = """query($owner:String!,$repo:String!,$n:Int!,$cursor:String){
  repository(owner:$owner,name:$repo){
    pullRequests(states:[MERGED,CLOSED],first:$n,after:$cursor,orderBy:{field:UPDATED_AT,direction:ASC}){
      pageInfo{hasNextPage}
      edges{cursor node{number title body state baseRefName updatedAt}}
    }
  }
}"""

BORS_MERGED_PREFIX = "[Merged by Bors] - "


def _pr_json_from_graphql(node: dict) -> dict:
    """One GraphQL PR node in `gh pr list --json` shape, so PRInfo.from_json stays the single place
    that decides what a PR's fields MEAN.

    Only the spellings gh normalizes need translating: it flattens `labels`/`contexts` out of their
    connections, renames a status context's `createdAt` to `startedAt`, and reports a Bot author as
    `is_bot` with an `app/`-prefixed login rather than as a bare `__typename`. Nothing downstream reads
    the prefix, but matching gh exactly is what lets the two paths be compared field for field."""
    commits = (node.get("commits") or {}).get("nodes") or [{}]
    status = ((commits[0] or {}).get("commit") or {}).get("status") or {}
    author = node.get("author") or {}
    is_bot = author.get("__typename") == "Bot"
    login = author.get("login", "")
    return {
        **{
            k: node.get(k)
            for k in (
                "number",
                "title",
                "body",
                "isDraft",
                "mergeable",
                "updatedAt",
                "headRefOid",
                "headRefName",
                "baseRefName",
            )
        },
        "headRepositoryOwner": node.get("headRepositoryOwner") or {},
        "headRepository": node.get("headRepository") or {},
        "author": {"login": f"app/{login}" if is_bot and login else login, "is_bot": is_bot},
        "labels": list((node.get("labels") or {}).get("nodes") or []),
        "statusCheckRollup": [
            {"context": c.get("context"), "state": c.get("state"), "startedAt": c.get("createdAt")}
            for c in (status.get("contexts") or [])
        ],
    }


class GitHub:
    @classmethod
    def for_repository(cls, repository, *, api=None, cache=None, ttl=15):
        """Select a qualified read source; never guess its credential or mirror.

        Forgejo supports metadata/discussion and read-only survey inventory.
        Full worker activation and writes retain their separate migration guard.
        """
        from tauceti_tools.forge import GITHUB, RepositoryRef

        if not isinstance(repository, RepositoryRef):
            raise ValueError("source selection requires a qualified RepositoryRef")
        if repository.forge == GITHUB:
            if api is not None or cache is not None:
                raise ValueError("GitHub reads use their existing transport")
            return cls(repository.name)
        if repository.forge.kind != "forgejo" or api is None:
            raise ValueError("Forgejo reads require an explicitly bound direct client")
        from .forgejo_reads import ForgejoReadSource

        return ForgejoReadSource(repository, api, cache=cache, ttl=ttl)

    def __init__(self, repo: str = TAUCETI):
        self.import_requests: set[tuple[int, str]] = set()
        if not isinstance(repo, str):
            raise ValueError("qualified repositories require GitHub.for_repository")
        self.repo = repo
        self._review_nodes = {}

    def refresh_pr_state(self, number, expected, observed=""):
        from .github_state import refresh_pr

        return refresh_pr(self.repo, number, expected, observed)

    def _gh(self, args: list[str]) -> subprocess.CompletedProcess:
        readonly = _gh_read_only(["gh", *args])
        if not readonly:
            transport.invalidate(args)
        try:
            if readonly and not transport.retry_reads():
                # Optional current-state checks must not park the round in an
                # in-place retry sleep. The caller can select other work or
                # continue its existing investigation on an unavailable read.
                return gh_run(["gh", *args], max_wait=0)
            return gh_run(["gh", *args])
        finally:
            if not readonly:
                transport.invalidate(args)

    def open_prs(self, *, page: int = OPEN_PR_PAGE) -> list[dict]:
        from .github_state import read

        available, rows = read(self.repo, "open_prs")
        if available:
            return rows
        with fallback():
            return transport.shared_read(["open_prs", self.repo, page], lambda: self._open_prs(page=page), ttl=15)

    def _open_prs(self, *, page: int = OPEN_PR_PAGE) -> list[dict]:
        """Every open PR, paged, in the same shape `gh pr list --json` returns (so PRInfo.from_json
        reads either).

        This is the query that opens every round, and `gh pr list` is the wrong shape for it at any
        size. It asks for `statusCheckRollup` — every check run and status context on every PR's head —
        when the survey reads exactly one thing out of that rollup: the `build` commit status. The
        rollup made one request whose server-side cost grew with the project, until at ~100 open PRs it
        ran ~10s against a gateway that gives up around 11 and failed about a quarter of the time. Its
        `--limit` was the other half of the problem: a limit is a silent truncation, so past it the
        survey would have started quietly missing PRs, which is worse than failing.

        Asking for the status contexts alone puts a page of 100 at ~3s, and paging puts a ceiling on
        what any ONE request costs, independent of how many PRs are open. The work still grows with the
        project, but it grows as more small requests rather than as one request drifting towards a
        timeout, and each page is retried on its own (see gh_run)."""
        owner, _, name = self.repo.partition("/")
        out: list[dict] = []
        seen: set[int] = set()
        truncated: list[int] = []
        cursor = None
        for _ in range(OPEN_PR_MAX_PAGES):
            args = ["api", "graphql", "-F", f"owner={owner}", "-F", f"repo={name}", "-F", f"n={page}"]
            if cursor:
                args += ["-F", f"cursor={cursor}"]
            p = self._gh([*args, "-f", f"query={_OPEN_PRS_QUERY}"])
            if p.returncode != 0:
                raise GitHubError(f"open PR query failed: {one_line(p.stderr or p.stdout, 160)}")
            try:
                payload = json.loads(p.stdout)
                if payload.get("errors"):
                    raise ValueError("GraphQL reported errors")
                conn = payload["data"]["repository"]["pullRequests"]
            except (ValueError, TypeError, KeyError) as e:
                raise GitHubError(f"open PR query returned no pull requests ({e})") from e
            for node in conn.get("nodes") or []:
                # Same principle as the page cap, one level down: a PR carrying more labels than we
                # asked for would come back quietly short, and the status pipeline reads labels.
                labels = node.get("labels") or {}
                if labels.get("totalCount", 0) > len(labels.get("nodes") or []):
                    truncated.append(node.get("number"))
                # Ordered by creation, which never changes, so a PR updated mid-scan cannot reorder
                # itself across a page boundary. Dedupe anyway: a skipped PR is invisible work, and
                # this is the one place that would hide it.
                if node and node.get("number") not in seen:
                    seen.add(node["number"])
                    out.append(_pr_json_from_graphql(node))
            info = conn.get("pageInfo") or {}
            if not info.get("hasNextPage"):
                if truncated:
                    log(f"open PR query: {len(truncated)} PR(s) carry more than 50 labels, e.g. #{truncated[0]}")
                return out
            cursor = info.get("endCursor")
        # Refusing here is the point: the alternative is returning a truncated list that reads as the
        # whole project, which is exactly the failure `--limit` used to hide.
        raise GitHubError(f"open PR query exceeded {OPEN_PR_MAX_PAGES} pages of {page} ({len(out)} PRs so far)")

    def pr_list(
        self, fields: list[str], *, author: str | None = None, state: str = "open", limit: int = 200
    ) -> list[dict]:
        from .github_state import read

        paced = contextlib.nullcontext()  # Only an open listing asks the state service first.
        if state == "open":
            available, rows = read(self.repo, "open_prs")
            paced = fallback()
            if available and all(all(f in row for f in fields) for row in rows):
                return [
                    {f: row[f] for f in fields}
                    for row in rows
                    if not author or row.get("author", {}).get("login") == author
                ]
        args = ["pr", "list", "--repo", self.repo, "--state", state, "--limit", str(limit), "--json", ",".join(fields)]
        if author:
            args += ["--author", author]
        with paced:
            p = self._gh(args)
        if p.returncode != 0:
            raise GitHubError(f"gh pr list failed: {p.stderr.strip()}")
        return json.loads(p.stdout or "[]")

    def merged_prs(self, search: str, *, limit: int = 200) -> list[dict]:
        """Native merges and unverified queue-closure candidates among `limit` closed matches.

        CLOSED candidates retain that state; targets verifies landing evidence lazily only for
        relevant items before counting them as complete. Coverage precedes state filtering.
        """
        args = ["pr", "list", "--repo", self.repo, "--state", "closed", "--search", search, "--limit", str(limit)]

        def fetch():
            p = self._gh([*args, "--json", "number,title,body,state,baseRefName"])
            if p.returncode != 0:
                raise GitHubError(f"gh pr list failed: {p.stderr.strip()}")
            rows = json.loads(p.stdout or "[]")
            return {
                "rows": [
                    d
                    for d in rows
                    if d.get("state") == "MERGED"
                    or (d.get("state") == "CLOSED" and str(d.get("title") or "").startswith(BORS_MERGED_PREFIX))
                ],
                "complete": len(rows) < limit,
            }

        from .targets import MergedPRs

        result = transport.shared_read(["merged_prs", "candidates-v3", self.repo, search, limit], fetch, ttl=120)
        return MergedPRs(result["rows"], complete=result["complete"])

    def closed_prs_after(self, cursor: str | None, *, before: float) -> tuple[list[dict], str | None, bool]:
        """One page of the closed pull requests, least recently updated first, after `cursor` (None: the
        first): the rows `merged_prs` would give, each with its `updatedAt`, the cursor for the next page,
        and whether to read on.
        The cursor stops at the last row updated before `before`, since an update can become visible
        after a later one. Raises GitHubError when the page cannot be read."""
        owner, _, name = self.repo.partition("/")
        args = ["api", "graphql", "-F", f"owner={owner}", "-F", f"repo={name}", "-F", "n=100"]
        if cursor:
            args += ["-f", f"cursor={cursor}"]
        p = self._gh([*args, "-f", f"query={_CLOSED_PRS_QUERY}"])
        if p.returncode != 0:
            raise GitHubError(f"closed PR query failed: {one_line(p.stderr or p.stdout, 160)}")
        try:
            payload = json.loads(p.stdout)
            if payload.get("errors"):
                raise ValueError("GraphQL reported errors")
            found = payload["data"]["repository"]["pullRequests"]
            edges, more = found["edges"], found["pageInfo"]["hasNextPage"] is True
            settled = [e["cursor"] for e in edges if _parse_iso8601(e["node"]["updatedAt"]) < before]
            rows = [e["node"] for e in edges]
        except (ValueError, TypeError, KeyError) as e:
            raise GitHubError(f"closed PR query returned no pull requests ({e})") from e
        landed = [d for d in rows if d["state"] == "MERGED" or str(d.get("title") or "").startswith(BORS_MERGED_PREFIX)]
        return landed, settled[-1] if settled else cursor, more and len(settled) == len(edges) > 0

    def target_marker_prs(self, *, limit: int = 200, search: str = "") -> list[dict]:
        """Number, title, body, head (`headRefOid`), base branch (`baseRefName`) and state (OPEN, CLOSED or
        MERGED, Bors landings included) of the
        `limit` most recently updated pull requests in any state whose body carries a target
        marker and matches the extra `search` terms: one search request, shared for two minutes."""
        query = f'{search} "tauceti-target:v1" in:body sort:updated-desc'.strip()
        args = ["pr", "list", "--repo", self.repo, "--state", "all", "--search", query, "--limit", str(limit)]

        def fetch():
            p = self._gh([*args, "--json", "number,title,body,state,headRefOid,baseRefName"])
            if p.returncode != 0:
                raise GitHubError(f"gh pr list failed: {p.stderr.strip()}")
            return json.loads(p.stdout or "[]")

        return transport.shared_read(["target_marker_prs", "candidates-v3", self.repo, limit, search], fetch, ttl=120)

    def target_queue_landed(self, number: int, branch: str) -> bool:
        return self.target_queue_landing(number, branch) is not None

    def target_queue_landing(self, number: int, branch: str) -> dict | None:
        """The queue landing `target_landings.queue_landing` proves, or None."""
        from .target_landings import queue_landing

        def fetch():
            failures = []

            def read_json(path):
                result = self._gh(["api", path])
                if result.returncode:
                    error = GitHubError("target landing evidence is unavailable")
                    failures.append(error)
                    raise error
                try:
                    return json.loads(result.stdout)
                except (ValueError, TypeError):
                    error = GitHubError("target landing evidence is malformed")
                    failures.append(error)
                    raise error from None

            def comments():
                rows = self.issue_comments(number)
                if rows is None:
                    error = GitHubError("target landing comments are unavailable")
                    failures.append(error)
                    raise error
                return rows

            landing = queue_landing(self.repo, number, branch, read_json=read_json, read_comments=comments)
            if failures:
                raise failures[0]
            return {"landing": landing}

        return transport.shared_read(["target_queue_landing", self.repo, number, branch], fetch, ttl=120)["landing"]

    def issue_list(
        self,
        repo: str,
        *,
        labels: list[str] | None = None,
        fields: list[str],
        state: str = "open",
        limit: int = 200,
        ttl: float = 120,
    ) -> list[dict]:
        """List issues in `repo` (explicit, since the client is bound to its own repo), filtered by
        ALL of `labels` (repeated --label = AND; gh handles slashes in label names). Each dict has
        the requested `fields`; a direct read is shared on the host for `ttl` seconds. Raises
        GitHubError on failure."""
        from .github_state import read

        paced = contextlib.nullcontext()  # Only an open listing asks the state service first.
        if state == "open":
            available, rows = read(repo, "open_issues")
            paced = fallback()
            if available and all(all(f in row for f in fields) for row in rows):
                return [
                    {f: row[f] for f in fields}
                    for row in rows
                    if all(lb in [x.get("name") for x in row.get("labels", [])] for lb in labels or [])
                ][:limit]
        args = ["issue", "list", "--repo", repo, "--state", state, "--limit", str(limit), "--json", ",".join(fields)]
        for label in labels or []:
            args += ["--label", label]

        def fetch():
            p = self._gh(args)
            if p.returncode != 0:
                raise GitHubError(f"gh issue list failed: {p.stderr.strip()}")
            return json.loads(p.stdout or "[]")

        with paced:
            return transport.shared_read(["issue_list", repo, fields, labels, state, limit], fetch, ttl=ttl)

    def pr_view(self, pr: int, fields: list[str]) -> dict | None:
        from .github_state import read

        available, row = read(self.repo, "pr", number=pr)
        if available and all(f in row for f in fields):
            return {f: row[f] for f in fields}
        with fallback():
            p = self._gh(["pr", "view", str(pr), "--repo", self.repo, "--json", ",".join(fields)])
        if p.returncode != 0:
            return None
        return json.loads(p.stdout or "{}")

    def live_pull(self, pr: int) -> dict | None:
        """The PR as GitHub reports it now, bypassing shared and cached state; None when unreadable."""
        with transport.read_context(fresh=True):
            result = self._gh(["api", f"repos/{self.repo}/pulls/{int(pr)}"])
        if result.returncode:
            return None
        try:
            return json.loads(result.stdout)
        except ValueError:
            return None

    def commit_status(self, sha: str, context: str) -> str:
        """The newest state of one commit-status context on `sha`, fresh; "" when absent or unreadable."""
        return str(self.commit_status_row(sha, context).get("state", ""))

    def commit_status_row(self, sha: str, context: str) -> dict:
        """The newest commit status of one context on `sha` (its `state` and `description`), fresh;
        {} when absent or unreadable."""
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            return {}
        with transport.read_context(fresh=True):
            result = self._gh(["api", f"repos/{self.repo}/commits/{sha}/status?per_page=100"])
        if result.returncode:
            return {}
        try:
            rows = [s for s in json.loads(result.stdout).get("statuses", []) if s.get("context") == context]
        except (ValueError, AttributeError):
            return {}
        return max(rows, key=lambda s: s.get("id") or 0) if rows else {}

    def add_label(self, pr: int, name: str) -> bool:
        result = self._gh(["api", "-X", "POST", f"repos/{self.repo}/issues/{int(pr)}/labels", "-f", f"labels[]={name}"])
        return result.returncode == 0

    def pull_for_head(self, owner: str, branch: str) -> int | None:
        """The number of the one open PR whose head is `owner:branch`, fresh; None when absent or unreadable."""
        if not re.fullmatch(r"[A-Za-z0-9-]+", owner) or not branch or any(ch in branch for ch in "&?# "):
            return None
        with transport.read_context(fresh=True):
            result = self._gh(["api", f"repos/{self.repo}/pulls?state=open&head={owner}:{branch}"])
        if result.returncode:
            return None
        try:
            rows = json.loads(result.stdout)
        except ValueError:
            return None
        return int(rows[0]["number"]) if isinstance(rows, list) and len(rows) == 1 else None

    def bump_repair_requested(self, pr: int, head: str) -> int | None:
        """Fresh proof of a stopped singleton, never a pending retry or speculative label."""
        if self.repo != TAUCETI or not re.fullmatch(r"[0-9a-f]{40}", head):
            return None
        try:
            with transport.read_context(fresh=True):
                result = self._gh(["api", f"repos/{self.repo}/pulls/{pr}"])
            if result.returncode:
                return None
            live = json.loads(result.stdout)
            if (
                live.get("state") != "open"
                or live.get("draft")
                or live.get("head", {}).get("sha") != head
                or live.get("base", {}).get("ref") != "main"
                or live.get("head", {}).get("repo", {}).get("full_name") != self.repo
                or live.get("user", {}).get("login") != "tauceti-review-bot[bot]"
                or {str(label.get("name", "")).lower() for label in live.get("labels", [])}
                & {"keep", "hold", "wip", "human", "on-hold", "do-not-close", "needs-rebase"}
            ):
                return None
            context = ssl.create_default_context()
            system_ca = Path("/etc/ssl/certs/ca-certificates.crt")
            if system_ca.is_file():
                context.load_verify_locations(cafile=str(system_ca))
            request = urllib.request.Request(
                "https://bors.taucetiproject.org/repositories/1/active-batches?base=main",
                headers={"User-Agent": "TauCetiWorker/1.0"},
            )
            with urllib.request.urlopen(request, timeout=20, context=context) as response:
                data = json.load(response)
            if (
                data.get("schema") != "tauceti-bors.observation/v1"
                or data.get("repo") != self.repo
                or data.get("base") != "main"
                or not isinstance(data.get("bump_repairs"), list)
            ):
                return None
            return next(
                (
                    r["batch_id"]
                    for r in data["bump_repairs"]
                    if isinstance(r, dict)
                    and r.get("pr") == pr
                    and r.get("head_sha") == head
                    and isinstance(r.get("batch_id"), int)
                    and r["batch_id"] > 0
                ),
                None,
            )
        except (
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            OSError,
            urllib.error.URLError,
            http.client.HTTPException,
        ) as error:
            log(f"bump #{pr}: integration handoff unavailable; leaving it for a later round ({type(error).__name__})")
            return None

    def rebase_requested(self, pr: int, head: str) -> bool:
        """A trusted sweep handoff for this exact head; stale requests spend no attempts."""
        if not re.fullmatch(r"[0-9a-f]{40}", head):
            return False
        from .import_repair import request_body
        from .survey_facts import rebase_heads

        comments = self.issue_comments(pr)
        # Remember a strict route across transient evidence read failures. This
        # is a veto only. It never authorizes a repair from cached information.
        if request_body(comments, head):
            self.import_requests.add((pr, head))
            return True
        if comments is not None:
            self.import_requests.discard((pr, head))
        return head in rebase_heads(comments)

    def rebase_request_body(self, pr: int, head: str) -> str:
        """Pass only authenticated exact-head evidence to the existing repair task."""
        from .import_repair import request_body
        from .survey_facts import rebase_heads

        if not re.fullmatch(r"[0-9a-f]{40}", head):
            return ""
        comments = self.issue_comments(pr)
        if body := request_body(comments, head):
            self.import_requests.add((pr, head))
            return body
        for comment in reversed(comments or []):
            if head in rebase_heads([comment]):
                body = comment["body"]
                # Do not silently truncate a diagnosis. The prompt can fetch
                # the original request if it exceeds this context budget.
                return body if len(body) <= 32768 else ""
        return ""

    def issue_comments(self, pr: int) -> list[dict] | None:
        """Complete shared history in REST shape, with direct fallback when unavailable.

        Fresh reads bypass the host cache; only a direct read context bypasses the mirror.
        """
        from .github_state import read

        available, rows = read(self.repo, "issue_comments", number=pr)
        if available:
            return rows
        with fallback():
            return transport.shared_read(["issue_comments", self.repo, pr], lambda: self._issue_comments(pr))

    def _query(self, query: str, **variables) -> dict | None:
        args = ["api", "graphql", "-f", f"query={query}"]
        for key, value in variables.items():
            if value is not None:
                args += ["-F", f"{key}={value}"]
        p = self._gh(args)
        try:
            payload = json.loads(p.stdout)
            return payload["data"] if p.returncode == 0 and not payload.get("errors") else None
        except (ValueError, TypeError, KeyError):
            return None

    def _connection(self, query, extract, **variables):
        """Page one connection; never return partial history on an error or bad cursor."""
        rows, cursor, cursors = [], None, set()
        for _ in range(OPEN_PR_MAX_PAGES):
            data = self._query(query, **variables, cursor=cursor)
            try:
                conn = extract(data)
                rows.extend(conn["nodes"])
                info = conn["pageInfo"]
                if not info["hasNextPage"]:
                    return rows
                cursor = info["endCursor"]
                if not cursor or cursor in cursors:
                    return None
                cursors.add(cursor)
            except (TypeError, KeyError):
                return None
        return None

    @staticmethod
    def _comment(node):
        author = node.get("author") or {}
        login = author.get("login", "")
        if author.get("__typename") == "Bot" and login and not login.endswith("[bot]"):
            login += "[bot]"
        return {
            "id": int(node["fullDatabaseId"]),
            "node_id": node["id"],
            "body": node["body"],
            "created_at": node["createdAt"],
            "updated_at": node["updatedAt"],
            "user": {"login": login},
            "author_association": node["authorAssociation"],
        }

    def _issue_comments(self, pr):
        from .github_catalog import CATALOG, prefer_rest, rest_collection

        if prefer_rest():
            return rest_collection(self, "issue_comments", number=pr)
        owner, name = self.repo.split("/", 1)
        connection = (
            "comments(first:100,after:$cursor){pageInfo{hasNextPage endCursor} nodes{"
            + CATALOG["fields"]["comment"]
            + "}}"
        )
        query = """query($owner:String!,$name:String!,$pr:Int!,$cursor:String){
          repository(owner:$owner,name:$name){issueOrPullRequest(number:$pr){
            ... on Issue{%s} ... on PullRequest{%s}}}}""" % (connection, connection)
        nodes = self._connection(
            query, lambda d: d["repository"]["issueOrPullRequest"]["comments"], owner=owner, name=name, pr=pr
        )
        try:
            return [self._comment(n) for n in nodes] if nodes is not None else None
        except (KeyError, TypeError, ValueError):
            return None

    def review_comments(self, pr: int) -> list[dict] | None:
        """All review (inline / thread) comments for a PR — distinct from issue_comments. A contested
        fix replies on a review thread, so the progress guard must count these too. None on failure."""
        from .github_state import read

        available, rows = read(self.repo, "review_comments", number=pr)
        if not available:
            with fallback():
                rows = transport.shared_read(["review_comments", self.repo, pr], lambda: self._review_comments(pr))
        if rows is not None:
            self._review_nodes.update({c["id"]: c["node_id"] for c in rows})
        return rows

    def _review_comments(self, pr):
        from .github_catalog import CATALOG, prefer_rest, rest_collection

        if prefer_rest():
            return rest_collection(self, "review_comments", number=pr)
        owner, name = self.repo.split("/", 1)
        # Bound nested pages to 20x20 rather than the 100x100 server-timeout trap. Each
        # overflowing thread gets its own continuation; deleting a thread must not look empty.
        fields = CATALOG["fields"]["review_comment"]
        conn_fields = f"pageInfo{{hasNextPage endCursor}} nodes{{{fields}}}"
        query = (
            """query($owner:String!,$name:String!,$pr:Int!,$cursor:String){
          repository(owner:$owner,name:$name){pullRequest(number:$pr){reviewThreads(first:20,after:$cursor){
            pageInfo{hasNextPage endCursor} nodes{id comments(first:20){%s}}
          }}}} """
            % conn_fields
        )
        threads = self._connection(
            query, lambda d: d["repository"]["pullRequest"]["reviewThreads"], owner=owner, name=name, pr=pr
        )
        if threads is None:
            return None
        rows = []
        try:
            for thread in threads:
                conn = thread["comments"]
                nodes = conn["nodes"]
                if conn["pageInfo"]["hasNextPage"]:
                    # Re-page only this oversized thread, with a simple, small query.
                    q = (
                        """query($id:ID!,$cursor:String){node(id:$id){... on PullRequestReviewThread{
                      comments(first:100,after:$cursor){%s}}}}"""
                        % conn_fields
                    )
                    nodes = self._connection(q, lambda d: d["node"]["comments"], id=thread["id"])
                    if nodes is None:
                        return None
                for n in nodes:
                    c = self._comment(n)
                    c["in_reply_to_id"] = int(n["replyTo"]["fullDatabaseId"]) if n.get("replyTo") else None
                    c.update(
                        {
                            "path": n.get("path"),
                            "line": n.get("line"),
                            "original_line": n.get("originalLine"),
                            "diff_hunk": n.get("diffHunk"),
                            "commit_id": (n.get("commit") or {}).get("oid"),
                            "original_commit_id": (n.get("originalCommit") or {}).get("oid"),
                        }
                    )
                    rows.append(c)
            return sorted(rows, key=lambda c: c["id"])
        except (KeyError, TypeError, ValueError):
            return None

    def pr_progress_state(self, pr: int) -> dict | None:
        """Head, lifecycle state and issue + review-thread comment count in ONE GraphQL request,
        replacing a `pr view` plus two paginated REST comment fetches. The progress guard runs this twice
        per guarded round per PR, so collapsing ~5 REST calls into 1 GraphQL call is the bulk of the
        round's GitHub spend. None on any failure (caller treats that as 'can't tell'). Review threads are
        fetched first:100; on the rare PR with more, we fall back to the exact paginated REST count so the
        guard never undercounts a comment that landed on a later thread. `edited` is when the description
        was last replaced (None: never), which lets the guard see a description repair."""
        from .github_state import read

        available, row = read(self.repo, "progress", number=pr)
        if available:
            return row
        paced = fallback()
        owner, _, name = self.repo.partition("/")
        q = (
            "query($owner:String!,$name:String!,$pr:Int!){repository(owner:$owner,name:$name){"
            "pullRequest(number:$pr){headRefOid state isDraft lastEditedAt labels(first:100){nodes{name}} "
            "comments{totalCount} reviewThreads(first:100){totalCount nodes{comments{totalCount}}}}}}"
        )
        with paced:
            p = self._gh(
                ["api", "graphql", "-f", f"query={q}", "-F", f"owner={owner}", "-F", f"name={name}", "-F", f"pr={pr}"]
            )
        if p.returncode != 0:
            return None
        try:
            payload = json.loads(p.stdout)
            if payload.get("errors"):
                return None
            d = payload["data"]["repository"]["pullRequest"]
            threads = d["reviewThreads"]
            if threads["totalCount"] > 100:  # beyond one page — get the exact count via REST
                with fallback():
                    return self._pr_progress_state_rest(pr, d["headRefOid"], d.get("state"))
            nc = d["comments"]["totalCount"] + sum(t["comments"]["totalCount"] for t in threads["nodes"])
            return {
                "head": d["headRefOid"],
                "ncomments": nc,
                "state": d.get("state"),
                **(
                    {"isDraft": d["isDraft"], "labels": d["labels"]["nodes"]}
                    if "isDraft" in d and "labels" in d
                    else {}
                ),
                **({"edited": d["lastEditedAt"]} if "lastEditedAt" in d else {}),
            }
        except (json.JSONDecodeError, KeyError, TypeError):
            return None

    def pr_description_repair(self, pr: int, edited: str | None, ncomments: int) -> bool | None:
        """Whether this account replaced the PR description after `edited`, its earlier edit time, and
        wrote one of the comments added since the PR had `ncomments`. Read from the PR in one request,
        because the mutation journal that records the same is optional. A peer's edit or reply is not
        this account's. None when it cannot be told: a failed read, or more review threads or new
        comments than the request shows."""
        owner, _, name = self.repo.partition("/")
        q = (
            "query($owner:String!,$name:String!,$pr:Int!){viewer{login} repository(owner:$owner,name:$name){"
            "pullRequest(number:$pr){lastEditedAt editor{login} "
            "comments(last:10){totalCount nodes{createdAt author{login}}} reviewThreads(first:100){totalCount "
            "nodes{comments(last:10){totalCount nodes{createdAt author{login}}}}}}}}"
        )
        p = self._gh(
            ["api", "graphql", "-f", f"query={q}", "-F", f"owner={owner}", "-F", f"name={name}", "-F", f"pr={pr}"]
        )
        if p.returncode != 0:
            return None
        try:
            payload = json.loads(p.stdout)
            if payload.get("errors"):
                return None
            me = payload["data"]["viewer"]["login"].lower()
            d = payload["data"]["repository"]["pullRequest"]
            threads = d["reviewThreads"]
            if threads["totalCount"] > 100:
                return None
            written = [d["comments"], *(t["comments"] for t in threads["nodes"])]
            new = sum(c["totalCount"] for c in written) - ncomments
            if d["lastEditedAt"] in (None, edited) or ((d["editor"] or {}).get("login") or "").lower() != me or new < 1:
                return False
            if new > 10:
                return None
            newest = sorted((n for c in written for n in c["nodes"]), key=lambda n: n["createdAt"], reverse=True)
            return any(((n["author"] or {}).get("login") or "").lower() == me for n in newest[:new])
        except (json.JSONDecodeError, KeyError, TypeError, AttributeError):
            return None

    def _pr_progress_state_rest(self, pr: int, head: str, state: str | None = None) -> dict | None:
        """Exact issue + review comment count via the paginated REST endpoints (the pre-GraphQL path),
        for the rare PR with >100 review threads. None if either fetch fails."""
        with transport.read_context(fresh=True):
            cs = self.issue_comments(pr)
            rcs = self.review_comments(pr)
        if cs is None or rcs is None:
            return None
        return {"head": head, "ncomments": len(cs) + len(rcs), "state": state}

    def api_jq(self, path: str, jq: str) -> str | None:
        def fetch():
            p = self._gh(["api", path, "--jq", jq])
            return p.stdout.strip() if p.returncode == 0 else None

        immutable = bool(re.search(r"/(git/trees|git/commits|commits)/[a-f0-9]{40}(?:\?|$)", path))
        if immutable or re.fullmatch(r"/?repos/[^/]+/[^/]+", path):
            return transport.shared_read(
                ["api_metadata", path, jq], fetch, ttl=86400 if immutable else 3600, immutable=immutable
            )
        return fetch()

    def reactions(self, comment_id: int) -> list[dict] | None:
        """Reactions on a pull-request review (thread) comment. Each carries {content, created_at
        (whole-second ISO 8601), user, id}. None on fetch failure (distinct from no reactions)."""

        from .github_state import read

        available, rows = read(self.repo, "reactions", id=comment_id)
        if available:
            return rows
        with fallback():
            return self._reactions_direct(comment_id)

    def _reactions_direct(self, comment_id: int) -> list[dict] | None:
        from .github_catalog import prefer_rest, rest_collection

        if prefer_rest():
            return rest_collection(self, "reactions", id=comment_id)

        def resolve_node():
            if comment_id in self._review_nodes:
                return self._review_nodes[comment_id]
            # A cold caller carrying only a REST id needs one lookup. Histories supply node ids
            # directly; immutable id mappings are safe to share, unlike live claim reactions.
            p = self._gh(["api", f"/repos/{self.repo}/pulls/comments/{comment_id}", "--jq", ".node_id"])
            return p.stdout.strip() if p.returncode == 0 and p.stdout.strip() else None

        node_id = transport.shared_read(["review_node", self.repo, comment_id], resolve_node, ttl=86400, immutable=True)
        if not node_id:
            return None
        query = """query($id:ID!,$cursor:String){node(id:$id){... on PullRequestReviewComment{
          reactions(first:100,after:$cursor){pageInfo{hasNextPage endCursor}
            nodes{databaseId content createdAt user{login}}}}}}"""
        nodes = self._connection(query, lambda d: d["node"]["reactions"], id=node_id)
        emojis = {
            "THUMBS_UP": "+1",
            "THUMBS_DOWN": "-1",
            "LAUGH": "laugh",
            "HOORAY": "hooray",
            "CONFUSED": "confused",
            "HEART": "heart",
            "ROCKET": "rocket",
            "EYES": "eyes",
        }
        try:
            return (
                [
                    {
                        "id": n["databaseId"],
                        "content": emojis[n["content"]],
                        "created_at": n["createdAt"],
                        "user": n.get("user") or {},
                    }
                    for n in nodes
                ]
                if nodes is not None
                else None
            )
        except (KeyError, TypeError):
            return None

    def fresh_claim_age(self, comment_id: int, emoji: str = CONTEST_CLAIM_EMOJI) -> int | None:
        """Seconds since the newest `emoji` reaction on this comment, or None if there is none (or the
        fetch failed — fail OPEN: a transient API error must not let a stale claim block work forever,
        and the worst case of a missed claim is a rare double-review, which we've accepted). A claim
        a worker on this host recorded locally (see add_reaction) counts like a reaction."""
        with transport.read_context(fresh=True, direct=True):
            rs = self.reactions(comment_id)
        newest = _local_claim(comment_id, emoji)[0]
        for r in rs or ():
            if r.get("content") != emoji:
                continue
            ts = _parse_iso8601(r.get("created_at"))
            if ts is not None and ts > newest:
                newest = ts
        if not newest:
            return None
        return max(0, int(time.time()) - newest)

    def add_reaction(self, comment_id: int, emoji: str = CONTEST_CLAIM_EMOJI) -> bool | None:
        """Claim a contest: add `emoji` to a review comment (idempotent per (login, content)). False on
        failure — a claim we couldn't post just means a peer may double up, which is acceptable.

        Whatever TAUCETI_REACTIONS says, the claim is first a file under the shared GitHub state
        directory, taken under its lock, so the workers sharing that directory exclude each other
        even when only some of them post reactions; None means one of them holds an unexpired claim,
        and then nothing is posted. With TAUCETI_REACTIONS=0 that file is the whole claim, and workers
        elsewhere cannot see it."""
        local = _record_local_claim(comment_id, emoji)
        if local is None or not reactions_enabled():
            return local
        p = self._gh(
            ["api", "-X", "POST", f"/repos/{self.repo}/pulls/comments/{comment_id}/reactions", "-f", f"content={emoji}"]
        )
        if p.returncode == 0:
            try:
                rid = json.loads(p.stdout)["id"]
                if not hasattr(self, "_claim_reaction_ids"):
                    self._claim_reaction_ids = {}
                self._claim_reaction_ids[(comment_id, emoji)] = rid
            except (ValueError, KeyError, TypeError):
                pass
        return p.returncode == 0

    def remove_reaction(self, comment_id: int, emoji: str = CONTEST_CLAIM_EMOJI) -> bool:
        """Release the claim add_reaction took: this process's record on the host and, with reactions
        on, our own `emoji` reaction on the review comment."""
        released = _release_local_claim(comment_id, emoji)
        if not reactions_enabled():
            return released
        deleted = self._delete_own_reaction(comment_id, emoji)
        return released and deleted

    def _delete_own_reaction(self, comment_id: int, emoji: str) -> bool:
        """Looks up the reaction id for THIS login, then deletes it; a no-op (True) if we hold none."""
        ids = getattr(self, "_claim_reaction_ids", {})
        rid = ids.get((comment_id, emoji))
        if rid is None:
            with transport.read_context(fresh=True, direct=True):
                rs = self.reactions(comment_id)
            if rs is None:
                return False
            mine = me()
            rid = next(
                (r["id"] for r in rs if r.get("content") == emoji and (r.get("user") or {}).get("login") == mine), None
            )
        if rid is None:
            return True
        p = self._gh(["api", "-X", "DELETE", f"/repos/{self.repo}/pulls/comments/{comment_id}/reactions/{rid}"])
        if p.returncode == 0:
            ids.pop((comment_id, emoji), None)
        return p.returncode == 0


def _local_claim_path(comment_id: int, emoji: str) -> Path:
    return transport.root() / "contest-claims" / f"{int(comment_id)}-{emoji}.json"


def _claimant() -> str:
    return f"{os.environ.get('TAUCETI_WORKER_ID', '')}:{os.getpid()}"


def _local_claim(comment_id: int, emoji: str) -> tuple[int, str | None]:
    """(epoch, holder) of the claim recorded on this host for a review comment; (0, None) without one."""
    try:
        record = json.loads(_local_claim_path(comment_id, emoji).read_text())
        return int(record["at"]), str(record["holder"])
    except (OSError, ValueError, KeyError, TypeError):
        return 0, None


def _local_claims_lock():
    return transport.locked(transport.root() / "contest-claims" / "claims.lock")


def _record_local_claim(comment_id: int, emoji: str) -> bool | None:
    path = _local_claim_path(comment_id, emoji)
    try:
        with _local_claims_lock():
            at, holder = _local_claim(comment_id, emoji)
            if holder not in (None, _claimant()) and time.time() - at < CONTEST_CLAIM_TTL:
                return None
            transport.atomic(path, {"at": int(time.time()), "holder": _claimant()})
            # A worker that died mid-review never released its record; nothing else would remove it.
            for other in path.parent.glob("*.json"):
                try:
                    if time.time() - other.stat().st_mtime >= CONTEST_CLAIM_TTL:
                        other.unlink()
                except OSError:
                    pass
    except OSError:
        return False
    return True


def _release_local_claim(comment_id: int, emoji: str) -> bool:
    try:
        with _local_claims_lock():
            if _local_claim(comment_id, emoji)[1] == _claimant():
                _local_claim_path(comment_id, emoji).unlink(missing_ok=True)
    except OSError:
        return False
    return True


def _parse_retry_after(raw: str | None) -> float | None:
    """A `Retry-After` header is either delta-seconds or an HTTP-date; return seconds-from-now, clamped to
    [0, 3600] (the server can send bogus/huge/negative values). Returns None when absent/unparseable."""
    if not raw:
        return None
    raw = raw.strip()
    secs: float | None = None
    try:
        secs = float(raw)
    except ValueError:
        try:
            from email.utils import parsedate_to_datetime

            secs = parsedate_to_datetime(raw).timestamp() - time.time()
        except (TypeError, ValueError, OverflowError):
            return None
    if secs is None:
        return None
    return max(0.0, min(3600.0, secs))
