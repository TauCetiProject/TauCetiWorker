"""Give every Forgejo account write on the lease repository through the `claims-writers` team.

Forgejo review and branch leases are refs under `refs/tauceti-claims/` in the small, empty repository
TauCetiProject/tauceti-claims (TauCeti decision 308), and everyone who leases must be able to push
there. The rule (`--rule all-users`, the default): every Forgejo account whose login is allowed, plus
our fleet accounts, minus a maintainer-managed removal list, is a member of an organization team that
holds code write on that one repository and nothing else. This makes the team's membership exactly
that set. One direction, idempotent: members who are not wanted are removed, which is how the removal
list takes effect.

If abuse appears, `--rule merged-prs` narrows the set to the fleet accounts and the Forgejo accounts
whose GitHub sign-in ID appears in the queue's landers file (`claims_access`), optionally with the
direct collaborators of the GitHub claim repository (`--github-user`), minus the same removal list.

The team is the only mechanism because of the credential: the token of `forgejo_team_sync`, a site
administrator limited to `read:admin` and `write:organization`. It cannot read or change a repository's
collaborators, and widening it to `write:repository` would let it write every repository, TauCeti
included. So before any member change, every run checks that the team holds exactly the lease
repository, not all repositories, and no unit above read except code write; otherwise it changes
nothing and exits nonzero. It never touches any other team, and never grants anything on TauCeti.

Removal list (`--removed-file`): one Forgejo login or numeric Forgejo user ID per line; `#` starts a
comment; blank lines are ignored; logins match case-insensitively. A missing file is an empty list.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

from tauceti_queue.forgejo_team_sync import forgejo_pages, github_collaborator_ids, request

LANDERS_SCHEMA = "tauceti-queue.claims-forgejo-landers/v1"
DATA = Path.home() / "TauCetiQueue-data"
# The only unit the team may hold above read, and the access it needs there.
CODE_UNIT = "repo.code"
TEAM_UNITS = {CODE_UNIT: "write"}
LOW_ACCESS = {"none", "read"}
# Never the lease repository or the lease team, whatever the arguments say.
PROTECTED_REPOSITORIES = {"taucetiproject/tauceti"}
PROTECTED_TEAMS = {"owners", "contributor-fleets"}
TEAM_DESCRIPTION = (
    "Every login-allowed Forgejo account: code write on TauCetiProject/tauceti-claims only, for "
    "refs/tauceti-claims/* leases. Kept by tauceti_queue.forgejo_claims_access; do not edit by hand."
)


class Refused(Exception):
    """A precondition failed; nothing was changed."""


def log(message):
    print(f"forgejo-claims-access: {message}", file=sys.stderr, flush=True)


def parse_removed(text):
    """(logins, ids): the removal list's lowercased logins and numeric user IDs."""
    logins, ids = set(), set()
    for line in text.splitlines():
        entry = line.split("#", 1)[0].strip()
        if not entry:
            continue
        if entry.isdigit():
            ids.add(int(entry))
        else:
            logins.add(entry.lower())
    return logins, ids


def read_removed(path):
    if not path.exists():
        log(f"{path} does not exist; no accounts are removed")
        return set(), set()
    return parse_removed(path.read_text())


def read_lander_ids(path):
    """GitHub user IDs of the landed Forgejo authors `claims_access` wrote."""
    document = json.loads(path.read_text())
    if not isinstance(document, dict) or document.get("schema") != LANDERS_SCHEMA:
        raise Refused(f"{path} is not a {LANDERS_SCHEMA} document")
    ids = {row["github_id"] for row in document.get("landers") or [] if isinstance(row.get("github_id"), int)}
    if not ids:
        raise Refused(f"{path} lists no landers")
    return ids


def plan(users, members, fleet_accounts, removed, github_ids=None, source_id=1):
    """(add, remove): Forgejo logins to add to and remove from the team.

    `github_ids` None is the all-users rule: every account whose login is allowed. Otherwise only the
    accounts signed in through GitHub (`source_id`, numeric `login_name`) with one of those IDs. Fleet
    accounts are wanted under either rule. Anyone on the removal list is not."""
    removed_logins, removed_ids = removed
    by_login = {user["login"].lower(): user for user in users}
    desired = {}
    for user in users:
        if github_ids is None:
            wanted = not user.get("prohibit_login")
        else:
            name = user.get("login_name") or ""
            wanted = user.get("source_id") == source_id and name.isdigit() and int(name) in github_ids
        if wanted:
            desired[user["login"].lower()] = user
    for login in fleet_accounts:
        desired.setdefault(login.lower(), by_login.get(login.lower(), {"login": login}))
    desired = {
        key: user for key, user in desired.items() if key not in removed_logins and user.get("id") not in removed_ids
    }
    current = {member["login"].lower(): member["login"] for member in members}
    add = sorted(user["login"] for key, user in desired.items() if key not in current)
    remove = sorted(login for key, login in current.items() if key not in desired)
    return add, remove


def team_problems(team, repositories, full_name):
    """What makes this team grant more than code write on `full_name`, other than its missing repository."""
    problems = []
    units = team.get("units_map")
    if not isinstance(units, dict) or units.get(CODE_UNIT) != TEAM_UNITS[CODE_UNIT]:
        problems.append(f"it does not grant write on {CODE_UNIT}, so its members cannot lease")
    if team.get("includes_all_repositories"):
        problems.append("it includes all repositories")
    if team.get("can_create_org_repo"):
        problems.append("it may create organization repositories")
    if team.get("permission") not in LOW_ACCESS | {"write"}:
        problems.append(f"its permission is {team.get('permission')}")
    for unit, access in sorted((units if isinstance(units, dict) else {}).items()):
        allowed = LOW_ACCESS | ({TEAM_UNITS[unit]} if unit in TEAM_UNITS else set())
        if access not in allowed:
            problems.append(f"it grants {access} on {unit}")
    others = sorted(repo["full_name"] for repo in repositories if repo["full_name"].lower() != full_name.lower())
    if others:
        problems.append(f"it holds {', '.join(others)}")
    return problems


def check_actions(repository, full_name):
    has_actions = (repository or {}).get("has_actions")
    if has_actions is True:
        log(f"ERROR: {full_name} has Actions enabled; native leases refuse it until an owner turns Actions off")
    elif has_actions is None:
        log(f"could not check whether {full_name} has Actions enabled with this token")


def sync(args, get=request):
    base = args.forgejo_url.rstrip("/")
    api = f"{base}/api/v1"
    full_name = f"{args.org}/{args.repository}"
    token = args.forgejo_token
    if full_name.lower() in PROTECTED_REPOSITORIES:
        raise Refused(f"{full_name} is not a lease repository; this sync never grants anything on it")
    if args.team.lower() in PROTECTED_TEAMS:
        raise Refused(f"{args.team} is not this sync's team; it never changes it")
    users = forgejo_pages(base, "admin/users", token, get)
    if not users:
        raise Refused("Forgejo listed no users")
    removed = read_removed(args.removed_file)
    github_ids = None
    if args.rule == "merged-prs":
        github_ids = read_lander_ids(args.landers_file)
        if args.github_user:
            github_ids |= github_collaborator_ids(args.github_repository, args.github_token, get)

    repositories = forgejo_pages(base, f"orgs/{quote(args.org)}/repos", token, get)
    repository = next((repo for repo in repositories if repo["full_name"].lower() == full_name.lower()), None)
    if repository is None:
        raise Refused(f"{full_name} does not exist")
    check_actions(repository, full_name)

    teams = forgejo_pages(base, f"orgs/{quote(args.org)}/teams", token, get)
    matches = [team for team in teams if team["name"].lower() == args.team.lower()]
    if matches:
        [team] = matches
    elif args.dry_run:
        log(f"would create team {args.team} with code write on {full_name}")
        team = None
    else:
        body = {
            "name": args.team,
            "description": TEAM_DESCRIPTION,
            "includes_all_repositories": False,
            "can_create_org_repo": False,
            "permission": "write",
            "units_map": TEAM_UNITS,
        }
        team, _ = get("POST", f"{api}/orgs/{quote(args.org)}/teams", token, body=body)
        log(f"created team {args.team} (id {team['id']})")

    team_repositories = forgejo_pages(base, f"teams/{team['id']}/repos", token, get) if team else []
    if team is not None:
        problems = team_problems(team, team_repositories, full_name)
        if problems:
            raise Refused(f"team {args.team} grants more than code write on {full_name}: {'; '.join(problems)}")
    members = forgejo_pages(base, f"teams/{team['id']}/members", token, get) if team else []
    add, remove = plan(users, members, args.fleet_account, removed, github_ids, args.github_source_id)
    known = {user["login"].lower() for user in users}
    for login in [login for login in add if login.lower() not in known]:
        log(f"fleet account {login} is not a Forgejo user; not adding it")
        add.remove(login)

    def change(verb, method, logins):
        for login in logins:
            if args.dry_run:
                log(f"would {verb} {login} ({args.team})")
                continue
            get(method, f"{api}/teams/{team['id']}/members/{quote(login)}", token)
            log(f"{verb} {login} ({args.team})")

    # Revocations first: neither attaching the repository nor a failing addition may keep an
    # unwanted member's access.
    change("remove", "DELETE", remove)
    if not any(repo["full_name"].lower() == full_name.lower() for repo in team_repositories):
        if args.dry_run:
            log(f"would add repository {full_name} to {args.team}")
        else:
            get("PUT", f"{api}/teams/{team['id']}/repos/{quote(args.org)}/{quote(args.repository)}", token)
            log(f"added repository {full_name} to {args.team}")
    change("add", "PUT", add)
    log(f"{len(members) + len(add) - len(remove)} members of {args.team}; {len(add)} added, {len(remove)} removed")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--forgejo-url", default="https://git.taucetiproject.org")
    parser.add_argument("--forgejo-token-file", type=Path, required=True)
    parser.add_argument("--org", default="TauCetiProject")
    parser.add_argument("--repository", default="tauceti-claims", help="the lease repository, in --org")
    parser.add_argument("--team", default="claims-writers")
    parser.add_argument("--rule", choices=("all-users", "merged-prs"), default="all-users")
    parser.add_argument(
        "--fleet-account",
        action="append",
        help="Forgejo login always wanted unless removed (repeatable; default tauceti-ai-for-science)",
    )
    parser.add_argument("--removed-file", type=Path, default=DATA / "forgejo-claims-removed.txt")
    parser.add_argument("--landers-file", type=Path, default=DATA / "claims-forgejo-landers.json")
    parser.add_argument("--github-source-id", type=int, default=1, help="Forgejo's GitHub OAuth source")
    parser.add_argument(
        "--github-user", help="with --rule merged-prs, also admit the GitHub claim repository's collaborators"
    )
    parser.add_argument("--github-repository", default="TauCetiProject/tauceti-claims")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.fleet_account is None:
        args.fleet_account = ["tauceti-ai-for-science"]
    args.github_token = None
    if args.github_user and args.rule == "merged-prs":
        args.github_token = subprocess.run(
            ["gh", "auth", "token", "--hostname", "github.com", "--user", args.github_user],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    args.forgejo_token = args.forgejo_token_file.read_text().strip()
    try:
        sync(args)
    except Refused as error:
        log(f"ERROR: {error}; changing nothing")
        raise SystemExit(1) from None
    except (OSError, ValueError) as error:
        # An API or file error stops the run where it happened; the next run starts over.
        log(f"ERROR: {type(error).__name__}: {error}; stopping")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
