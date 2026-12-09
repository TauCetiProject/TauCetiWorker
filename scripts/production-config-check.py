#!/usr/bin/env python3
"""Compare live production configuration that git does not hold with docs/production-config.md.

Usage: python3 -I scripts/production-config-check.py [--only AREA ...] [--list]

Read-only: every check is a GET, a list command or a file read over SSH. Output never includes a
credential or an exception's text, only fixed messages and the exception's class. Each area needs
its own access; a check that can't get it reports SKIP, which is not drift. Areas:

  github     `gh` logged in as an org owner
  forgejo    FORGEJO_TOKEN_FILE: a Forgejo token with read:organization and read:repository
  cloudflare `wrangler` logged in to the tauceti account
  queue      nothing (the queue's public /status)
  hosts      `ssh` to tauchonki, tauchonki2, chungus4 and chungus5; chungus2's fleet inventory.json

Most checks compare a snapshot under docs/production-config/ with the live object, after removing
fields the service adds on reads. Exit status: 0 when every check that ran matches, 1 on any drift,
2 on a usage error. When configuration changes on purpose, update the inventory, the snapshot and
any expectation here in the same change.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

CLOUDFLARE_ACCOUNT = "ec2169bdf033f56b009956d4b64ba8ef"
FORGEJO_API = "https://git.taucetiproject.org/api/v1"
QUEUE_STATUS = "https://queue.taucetiproject.org/status"
GITHUB_ORG = "TauCetiProject"
# Cloudflare refuses urllib's default agent on the queue endpoint.
USER_AGENT = "tauceti-production-config-check"
ALL_HOSTS = ("tauchonki", "tauchonki2", "chungus4", "chungus5")
WORKER_HOSTS = ("tauchonki", "chungus4", "chungus5")

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "docs", "production-config")
GITHUB_SNAPSHOTS = os.path.join(ROOT, "github")
FORGEJO_SNAPSHOTS = os.path.join(ROOT, "forgejo")
QUEUE_SETTINGS = os.path.join(ROOT, "queue", "settings.json")

# docs/production-config.md, C7: every rule on tauceti-cache, as (prefix, enabled, action).
EXPECTED_CACHE_LIFECYCLE = [
    ("(all prefixes)", "Yes", "Abort incomplete multipart uploads after 7 days"),
    ("artifacts/TauCetiProject/TauCeti-unaudited/", "Yes", "Expire objects after 2 days"),
    ("revisions/TauCetiProject/TauCeti-unaudited/", "Yes", "Expire objects after 2 days"),
]
# docs/production-config.md, H6: worker env names set with `tauceti-fleet workers HOST --env`.
EXPECTED_WORKER_ENV = {
    "CLAIM_REPO",
    "TAUCETI_BUMP_PUSH_SERVICE",
    "TAUCETI_FORGEJO_ADOPTED_AUTHOR_IDS",
    "TAUCETI_FORGEJO_PR_CI",
    "TAUCETI_FORGEJO_RECOVERY_AUTHOR_IDS",
    "TAUCETI_FORGEJO_TOKEN_FILE",
    "TAUCETI_PRIORITY_LABELS",
    "TAUCETI_REVIEW_APP_DIR",
}
EXPECTED_WORKER_ENV_BY_HOST = {"tauchonki": {"TAUCETI_LEGACY_DATA_ROOT"}}
# Fields GitHub or Forgejo add to a GET that a create request neither takes nor needs.
VOLATILE = {
    "id",
    "node_id",
    "source",
    "source_type",
    "_links",
    "created_at",
    "updated_at",
    "current_user_can_bypass",
    "url",
    "html_url",
    "contexts_url",
    "users_url",
    "teams_url",
    "apps_url",
    "runners_url",
    "selected_repositories_url",
    "inherited",
}
# Org fields compared with github/org-settings.json (the snapshot's own keys, minus the plan).


class Unavailable(Exception):
    """The check could not read the live object; reported as SKIP."""


@dataclass
class Result:
    area: str
    name: str
    status: str  # OK, DRIFT or SKIP
    detail: str


def run(cmd: list[str], timeout: int = 90, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, check=False)
    except FileNotFoundError as error:
        raise Unavailable(f"{cmd[0]} not installed") from error
    except subprocess.TimeoutExpired as error:
        raise Unavailable(f"{cmd[0]} timed out") from error


def load(path: str) -> object:
    with open(path) as handle:
        return json.load(handle)


def strip_volatile(value: object) -> object:
    if isinstance(value, dict):
        return {key: strip_volatile(item) for key, item in value.items() if key not in VOLATILE}
    if isinstance(value, list):
        return [strip_volatile(item) for item in value]
    return value


def compare(area: str, name: str, live: object, recorded: object) -> Result:
    same = strip_volatile(live) == strip_volatile(recorded)
    return Result(
        area, name, "OK" if same else "DRIFT", "matches the snapshot" if same else "live differs from the snapshot"
    )


def guarded(results: list[Result], area: str, name: str, check: Callable[[], Result | list[Result]]) -> None:
    """Run one check, keeping every earlier result whatever this one does."""
    try:
        outcome = check()
    except Unavailable as error:
        results.append(Result(area, name, "SKIP", str(error)))
        return
    except Exception as error:  # never print the message: it may quote a header or a URL with a token
        results.append(Result(area, name, "SKIP", f"unexpected {type(error).__name__}"))
        return
    results.extend(outcome if isinstance(outcome, list) else [outcome])


# --- GitHub -----------------------------------------------------------------------------------


class Missing(Exception):
    """GitHub answered 404: the object is gone (or the caller can't see it)."""


def gh_json(path: str) -> object:
    proc = run(["gh", "api", "--paginate", path])
    if proc.returncode != 0:
        if "HTTP 404" in proc.stderr:
            raise Missing(path)
        raise Unavailable("gh api failed (not logged in, no access, or GitHub unavailable)")
    return json.loads(proc.stdout.replace("][", ","))


def snapshot_paths() -> list[tuple[str, str]]:
    """(snapshot file, API path) for every recorded ruleset, branch protection and Actions policy."""
    pairs = []
    for name in sorted(os.listdir(GITHUB_SNAPSHOTS)):
        parts = name.removesuffix(".json").split(".")
        if len(parts) == 3 and parts[1] == "ruleset":
            pairs.append((name, f"repos/{GITHUB_ORG}/{parts[0]}/rulesets/{parts[2]}"))
        elif len(parts) == 2 and parts[1] == "main-protection":
            pairs.append((name, f"repos/{GITHUB_ORG}/{parts[0]}/branches/main/protection"))
        elif len(parts) == 2 and parts[0] == "org-actions-policy":
            pairs.append((name, f"orgs/{GITHUB_ORG}/actions/policies/{parts[1]}"))
    return pairs


def check_snapshot(name: str, path: str) -> Result:
    try:
        live = gh_json(path)
    except Missing:
        return Result("github", name, "DRIFT", f"{path} returns 404: deleted")
    return compare("github", name, live, load(os.path.join(GITHUB_SNAPSHOTS, name)))


def check_unrecorded_github_objects() -> list[Result]:
    """Rulesets and Actions policies that exist live but have no snapshot."""
    recorded = {name for name, _ in snapshot_paths()}
    extra = []
    policies = gh_json(f"orgs/{GITHUB_ORG}/actions/policies")
    for policy in policies.get("policies", []) if isinstance(policies, dict) else []:
        if f"org-actions-policy.{policy['id']}.json" not in recorded:
            extra.append(f"Actions policy {policy['id']}")
    repos = gh_json(f"orgs/{GITHUB_ORG}/repos?per_page=100")
    for repo in repos if isinstance(repos, list) else []:
        if repo.get("archived"):
            continue
        try:
            rulesets = gh_json(f"repos/{GITHUB_ORG}/{repo['name']}/rulesets?includes_parents=false")
        except Missing:
            continue
        for ruleset in rulesets if isinstance(rulesets, list) else []:
            if f"{repo['name']}.ruleset.{ruleset['id']}.json" not in recorded:
                extra.append(f"{repo['name']} ruleset {ruleset['id']} ({ruleset.get('name')})")
    return [
        Result(
            "github",
            "live rulesets and Actions policies without a snapshot",
            "DRIFT" if extra else "OK",
            "; ".join(extra) or "none",
        )
    ]


def check_runner_groups() -> Result:
    live = gh_json(f"orgs/{GITHUB_ORG}/actions/runner-groups?per_page=100")
    groups = live.get("runner_groups", []) if isinstance(live, dict) else []
    shaped = []
    for group in groups:
        entry = {
            key: group.get(key)
            for key in (
                "id",
                "name",
                "visibility",
                "allows_public_repositories",
                "restricted_to_workflows",
                "selected_workflows",
                "default",
            )
        }
        entry["selected_repositories"] = None
        if group.get("visibility") == "selected":
            repos = gh_json(f"orgs/{GITHUB_ORG}/actions/runner-groups/{group['id']}/repositories?per_page=100")
            entry["selected_repositories"] = sorted(
                repo["full_name"] for repo in (repos.get("repositories", []) if isinstance(repos, dict) else [])
            )
        shaped.append(entry)
    recorded = load(os.path.join(GITHUB_SNAPSHOTS, "runner-groups.json"))
    key = lambda group: group["id"]  # noqa: E731
    same = sorted(shaped, key=key) == sorted(recorded, key=key)  # type: ignore[arg-type]
    return Result(
        "github",
        "runner groups (ids, workflows, repositories)",
        "OK" if same else "DRIFT",
        "matches the snapshot" if same else "live differs from the snapshot",
    )


def check_org_settings() -> Result:
    live = gh_json(f"orgs/{GITHUB_ORG}")
    recorded = load(os.path.join(GITHUB_SNAPSHOTS, "org-settings.json"))
    assert isinstance(live, dict) and isinstance(recorded, dict)
    differing = sorted(key for key in recorded if key != "plan" and live.get(key) != recorded[key])
    return Result(
        "github", "org settings", "DRIFT" if differing else "OK", ", ".join(differing) or "matches the snapshot"
    )


def check_github() -> list[Result]:
    results: list[Result] = []
    for name, path in snapshot_paths():
        guarded(results, "github", name, lambda name=name, path=path: check_snapshot(name, path))
    guarded(results, "github", "unrecorded objects", check_unrecorded_github_objects)
    guarded(results, "github", "runner groups", check_runner_groups)
    guarded(results, "github", "org settings", check_org_settings)
    return results


# --- Forgejo ----------------------------------------------------------------------------------


def forgejo_get(path: str, token: str) -> object:
    request = urllib.request.Request(
        f"{FORGEJO_API}{path}", headers={"Authorization": f"token {token}", "User-Agent": USER_AGENT}
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        raise Unavailable(f"Forgejo answered HTTP {error.code}") from None
    except (urllib.error.URLError, TimeoutError, ValueError) as error:
        raise Unavailable(f"Forgejo request failed ({type(error).__name__})") from None


def forgejo_token() -> str:
    path = os.environ.get("FORGEJO_TOKEN_FILE")
    if not path:
        raise Unavailable("FORGEJO_TOKEN_FILE not set")
    try:
        with open(os.path.expanduser(path)) as handle:
            token = handle.read().strip()
    except OSError as error:
        raise Unavailable(f"FORGEJO_TOKEN_FILE unreadable ({type(error).__name__})") from None
    if not token or any(char.isspace() for char in token):
        raise Unavailable("FORGEJO_TOKEN_FILE does not hold a single token")
    return token


def forgejo_teams(token: str) -> list[dict[str, object]]:
    teams = forgejo_get("/orgs/TauCetiProject/teams?limit=50", token)
    assert isinstance(teams, list)
    shaped = []
    for team in teams:
        repos = forgejo_get(f"/teams/{team['id']}/repos?limit=50", token)
        assert isinstance(repos, list)
        entry = {
            key: team.get(key)
            for key in (
                "name",
                "description",
                "permission",
                "units_map",
                "includes_all_repositories",
                "can_create_org_repo",
            )
        }
        entry["repositories"] = sorted(repo["full_name"] for repo in repos)
        shaped.append(entry)
    return sorted(shaped, key=lambda team: str(team["name"]))


def forgejo_repositories(token: str) -> dict[str, object]:
    recorded = load(os.path.join(FORGEJO_SNAPSHOTS, "repositories.json"))
    assert isinstance(recorded, dict)
    live: dict[str, object] = {}
    for name, fields in recorded.items():
        repo = forgejo_get(f"/repos/{name}", token)
        assert isinstance(repo, dict)
        entry = {key: repo.get(key) for key in fields if key != "collaborators"}
        collaborators = forgejo_get(f"/repos/{name}/collaborators?limit=50", token)
        assert isinstance(collaborators, list)
        entry["collaborators"] = {
            user["login"]: forgejo_get(f"/repos/{name}/collaborators/{user['login']}/permission", token)["permission"]  # type: ignore[index]
            for user in collaborators
        }
        live[name] = entry
    return live


def check_forgejo() -> list[Result]:
    results: list[Result] = []
    try:
        token = forgejo_token()
    except Unavailable as error:
        return [Result("forgejo", "all", "SKIP", str(error))]
    guarded(
        results,
        "forgejo",
        "teams.json",
        lambda: compare(
            "forgejo",
            "teams.json (permissions, units, repositories)",
            forgejo_teams(token),
            load(os.path.join(FORGEJO_SNAPSHOTS, "teams.json")),
        ),
    )
    guarded(
        results,
        "forgejo",
        "repositories.json",
        lambda: compare(
            "forgejo",
            "repositories.json (units incl. Actions, collaborators)",
            forgejo_repositories(token),
            load(os.path.join(FORGEJO_SNAPSHOTS, "repositories.json")),
        ),
    )
    guarded(
        results,
        "forgejo",
        "TauCeti.branch-protections.json",
        lambda: compare(
            "forgejo",
            "TauCeti.branch-protections.json",
            forgejo_get("/repos/TauCetiProject/TauCeti/branch_protections", token),
            load(os.path.join(FORGEJO_SNAPSHOTS, "TauCeti.branch-protections.json")),
        ),
    )
    return results


# --- Cloudflare -------------------------------------------------------------------------------


def parse_lifecycle(text: str) -> list[tuple[str, str, str]]:
    """Every rule in `wrangler r2 bucket lifecycle list` text, as (prefix, enabled, action), sorted."""
    rules = []
    current: dict[str, str] = {}
    for line in [*text.splitlines(), ""]:
        key, _, value = line.partition(":")
        if value and key.strip() in {"name", "enabled", "prefix", "action"}:
            if key.strip() == "name" and current:
                rules.append(current)
                current = {}
            current[key.strip()] = value.strip()
        elif not line.strip() and current:
            rules.append(current)
            current = {}
    return sorted((rule.get("prefix", ""), rule.get("enabled", ""), rule.get("action", "")) for rule in rules)


def check_cache_lifecycle() -> Result:
    env = dict(os.environ, CLOUDFLARE_ACCOUNT_ID=CLOUDFLARE_ACCOUNT)
    proc = run(["wrangler", "r2", "bucket", "lifecycle", "list", "tauceti-cache"], env=env)
    if proc.returncode != 0:
        raise Unavailable("wrangler failed (not logged in?)")
    rules = parse_lifecycle(proc.stdout)
    expected = sorted(EXPECTED_CACHE_LIFECYCLE)
    if rules == expected:
        return Result("cloudflare", "tauceti-cache lifecycle", "OK", f"{len(rules)} rules as recorded")
    missing = [rule for rule in expected if rule not in rules]
    extra = [rule for rule in rules if rule not in expected]
    detail = "; ".join(
        [*(f"missing {r[0]}: {r[2]}" for r in missing), *(f"unrecorded {r[0]}: {r[1]}, {r[2]}" for r in extra)]
    )
    return Result("cloudflare", "tauceti-cache lifecycle", "DRIFT", detail)


def check_cloudflare() -> list[Result]:
    results: list[Result] = []
    guarded(results, "cloudflare", "tauceti-cache lifecycle", check_cache_lifecycle)
    return results


# --- Queue ------------------------------------------------------------------------------------


def check_queue_settings() -> Result:
    try:
        request = urllib.request.Request(QUEUE_STATUS, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=60) as response:
            live = json.load(response).get("settings")
    except (urllib.error.URLError, TimeoutError, ValueError) as error:
        raise Unavailable(f"queue status unavailable ({type(error).__name__})") from None
    recorded = load(QUEUE_SETTINGS)
    if not isinstance(live, dict) or not isinstance(recorded, dict):
        raise Unavailable("queue status has no settings object")
    differing = sorted(key for key in set(live) | set(recorded) if live.get(key) != recorded.get(key))
    return Result(
        "queue",
        "effective runtime settings",
        "DRIFT" if differing else "OK",
        ", ".join(differing) or "matches the snapshot",
    )


def check_queue() -> list[Result]:
    results: list[Result] = []
    guarded(results, "queue", "settings", check_queue_settings)
    return results


# --- Hosts ------------------------------------------------------------------------------------


def duplicate_hosts(inventory: object) -> list[str]:
    """Targets or aliases claimed by more than one entry of the fleet's inventory.json.

    inventory.json maps an entry name to {"target", "aliases", "profile", "machine_id", ...}.
    """
    owners: dict[str, set[str]] = {}
    for name, entry in inventory.items() if isinstance(inventory, dict) else []:
        if not isinstance(entry, dict):
            continue
        for label in {str(entry.get("target") or name), *map(str, entry.get("aliases") or [])}:
            owners.setdefault(label, set()).add(name)
    return sorted(f"{label} ({', '.join(sorted(names))})" for label, names in owners.items() if len(names) > 1)


def check_fleet_inventory() -> Result:
    config = os.environ.get("TAUCETI_FLEET_CONFIG", "~/.config/tauceti-fleet")
    path = os.path.expanduser(os.path.join(config, "inventory.json"))
    try:
        inventory = load(path)
    except (OSError, json.JSONDecodeError) as error:
        raise Unavailable(f"inventory.json unreadable ({type(error).__name__})") from None
    duplicates = duplicate_hosts(inventory)
    return Result(
        "hosts",
        "fleet inventory.json: one entry per host",
        "DRIFT" if duplicates else "OK",
        "; ".join(duplicates) or "no duplicates",
    )


# One SSH call per host. Each section ends with a status line, so a failure in one command is
# reported instead of being read as an empty, matching answer.
HOST_PROBE = r"""
ls ~/.config/systemd/user/tauceti*.d/*.conf /etc/systemd/system/tauceti*.d/*.conf 2>/dev/null
echo "@@dropins"
systemctl --user is-enabled lake-cache-dedupe.timer 2>/dev/null
echo "@@dedupe"
jq -r '(.worker_env // {}) | keys[]' ~/.config/tauceti-fleet/host.json
echo "@@env $?"
"""


def parse_host_probe(output: str) -> dict[str, object]:
    sections: dict[str, object] = {}
    lines: list[str] = []
    for line in output.splitlines():
        if line.startswith("@@"):
            tag, _, status = line[2:].partition(" ")
            sections[tag] = lines
            if status:
                sections[f"{tag}_status"] = int(status)
            lines = []
        elif line.strip():
            lines.append(line.strip())
    return sections


def check_host(host: str) -> list[Result]:
    proc = run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", host, HOST_PROBE])
    sections = parse_host_probe(proc.stdout)
    if "env" not in sections:
        raise Unavailable("ssh failed")
    results = []
    dropins = [path.split("/systemd/")[-1] for path in sections.get("dropins", [])]  # type: ignore[union-attr]
    results.append(
        Result("hosts", f"{host} drop-ins on tauceti units", "DRIFT" if dropins else "OK", ", ".join(dropins) or "none")
    )
    dedupe = " ".join(sections.get("dedupe", []))  # type: ignore[arg-type]
    if dedupe in ("enabled", "static", "linked"):
        results.append(Result("hosts", f"{host} hand-installed lake-cache-dedupe.timer", "DRIFT", dedupe))
    if host in WORKER_HOSTS:
        if sections.get("env_status") != 0:
            results.append(Result("hosts", f"{host} worker env", "SKIP", "host.json or jq unavailable"))
        else:
            names = set(sections["env"])  # type: ignore[arg-type]
            expected = EXPECTED_WORKER_ENV | EXPECTED_WORKER_ENV_BY_HOST.get(host, set())
            unrecorded, absent = sorted(names - expected), sorted(expected - names)
            detail = "; ".join(
                part
                for part in (
                    unrecorded and f"unrecorded: {', '.join(unrecorded)}",
                    absent and f"missing: {', '.join(absent)}",
                )
                if part
            )
            results.append(
                Result(
                    "hosts",
                    f"{host} worker env names",
                    "DRIFT" if detail else "OK",
                    detail or f"{len(names)} names as recorded",
                )
            )
    return results


def check_hosts() -> list[Result]:
    results: list[Result] = []
    guarded(results, "hosts", "fleet inventory.json", check_fleet_inventory)
    for host in ALL_HOSTS:
        guarded(results, "hosts", host, lambda host=host: check_host(host))
    return results


CHECKS: dict[str, Callable[[], list[Result]]] = {
    "cloudflare": check_cloudflare,
    "forgejo": check_forgejo,
    "github": check_github,
    "hosts": check_hosts,
    "queue": check_queue,
}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", nargs="+", choices=sorted(CHECKS), help="run only these areas")
    parser.add_argument("--list", action="store_true", help="list the areas and exit")
    args = parser.parse_args(argv)
    if args.list:
        print("\n".join(sorted(CHECKS)))
        return 0
    drift = False
    for area in args.only or sorted(CHECKS):
        for result in CHECKS[area]():
            drift |= result.status == "DRIFT"
            print(f"{result.status:5} {result.area:10} {result.name}: {result.detail}")
    return 1 if drift else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
