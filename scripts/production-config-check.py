#!/usr/bin/env python3
"""Compare live production configuration that git does not hold with docs/production-config.md.

Usage: python3 -I scripts/production-config-check.py [--only AREA ...] [--list]

Read-only: every check is a GET, a list command or a file read over SSH, and no check prints a
credential. Each area needs its own access; a check that can't get it is reported as SKIP, not as
drift. Areas and what they need:

  github     `gh` logged in as an org owner (org Actions event policies, App installations)
  forgejo    FORGEJO_TOKEN_FILE: a Forgejo token with read:organization and read:repository
  cloudflare `wrangler` logged in to the tauceti account (CLOUDFLARE_ACCOUNT_ID is set here)
  hosts      `ssh` to tauchonki, tauchonki2, chungus4 and chungus5

Exit status: 0 when every check that ran matches, 1 on any drift, 2 on a usage error.
When a check fails because the configuration changed on purpose, update the inventory and the
expectation here in the same change.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

CLOUDFLARE_ACCOUNT = "ec2169bdf033f56b009956d4b64ba8ef"
FORGEJO_API = "https://git.taucetiproject.org/api/v1"
GITHUB_ORG = "TauCetiProject"
WORKER_HOSTS = ("tauchonki", "chungus4", "chungus5")
ALL_HOSTS = ("tauchonki", "tauchonki2", "chungus4", "chungus5")

# docs/production-config.md, C7: decision 298's rules, plus Cloudflare's default multipart rule.
EXPECTED_CACHE_LIFECYCLE = {
    "artifacts/TauCetiProject/TauCeti-unaudited/": "Expire objects after 2 days",
    "revisions/TauCetiProject/TauCeti-unaudited/": "Expire objects after 2 days",
    "(all prefixes)": "Abort incomplete multipart uploads after 7 days",
}
# docs/production-config.md, F7, F8 and F11.
EXPECTED_FORGEJO_TEAMS = {"Owners", "contributor-fleets", "claims-writers"}
EXPECTED_FORGEJO_TEAM_REPOS = {
    "contributor-fleets": ["TauCetiProject/TauCeti"],
    "claims-writers": ["TauCetiProject/tauceti-claims"],
}
EXPECTED_FORGEJO_MAIN_PUSHERS = ["tauceti-main-sync"]
# docs/production-config.md, H6: worker env names set with `tauceti-fleet workers HOST --env`.
# A name not listed here is drift until it is recorded; a temporary setting left behind shows up here.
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


@dataclass
class Result:
    area: str
    name: str
    status: str  # OK, DRIFT or SKIP
    detail: str


def run(cmd: list[str], timeout: int = 60, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, check=False)


def ssh(host: str, command: str) -> subprocess.CompletedProcess[str]:
    return run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", host, command], timeout=90)


# --- Cloudflare -------------------------------------------------------------------------------


def parse_lifecycle(text: str) -> dict[str, tuple[str, str]]:
    """Parse `wrangler r2 bucket lifecycle list` text into prefix -> (enabled, action)."""
    rules: dict[str, tuple[str, str]] = {}
    current: dict[str, str] = {}
    for line in text.splitlines() + [""]:
        if ":" in line and line.split(":", 1)[0].strip() in {"name", "enabled", "prefix", "action"}:
            key, value = line.split(":", 1)
            current[key.strip()] = value.strip()
        elif not line.strip() and current:
            if "prefix" in current:
                rules[current["prefix"]] = (current.get("enabled", ""), current.get("action", ""))
            current = {}
    return rules


def check_cache_lifecycle() -> Result:
    env = dict(os.environ, CLOUDFLARE_ACCOUNT_ID=CLOUDFLARE_ACCOUNT)
    try:
        proc = run(["wrangler", "r2", "bucket", "lifecycle", "list", "tauceti-cache"], env=env)
    except (FileNotFoundError, subprocess.TimeoutExpired) as error:
        return Result("cloudflare", "tauceti-cache lifecycle", "SKIP", f"wrangler unavailable: {error}")
    if proc.returncode != 0:
        return Result("cloudflare", "tauceti-cache lifecycle", "SKIP", "wrangler failed (not logged in?)")
    rules = parse_lifecycle(proc.stdout)
    problems = []
    for prefix, action in EXPECTED_CACHE_LIFECYCLE.items():
        got = rules.get(prefix)
        if got is None:
            problems.append(f"missing rule for {prefix}")
        elif got != ("Yes", action):
            problems.append(f"{prefix}: {got[0]}, {got[1]}")
    for prefix in sorted(set(rules) - set(EXPECTED_CACHE_LIFECYCLE)):
        problems.append(f"unrecorded rule for {prefix}: {rules[prefix][1]}")
    if problems:
        return Result("cloudflare", "tauceti-cache lifecycle", "DRIFT", "; ".join(problems))
    return Result("cloudflare", "tauceti-cache lifecycle", "OK", f"{len(rules)} rules as recorded")


# --- Forgejo ----------------------------------------------------------------------------------


def forgejo_get(path: str, token: str) -> object:
    request = urllib.request.Request(f"{FORGEJO_API}{path}", headers={"Authorization": f"token {token}"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


def forgejo_token() -> str | None:
    path = os.environ.get("FORGEJO_TOKEN_FILE")
    if not path:
        return None
    with open(os.path.expanduser(path)) as handle:
        return handle.read().strip()


def check_forgejo() -> list[Result]:
    token = forgejo_token()
    if token is None:
        return [Result("forgejo", "teams and repositories", "SKIP", "FORGEJO_TOKEN_FILE not set")]
    results = []
    claims = forgejo_get("/repos/TauCetiProject/tauceti-claims", token)
    assert isinstance(claims, dict)
    results.append(
        Result(
            "forgejo",
            "tauceti-claims Actions off",
            "OK" if claims.get("has_actions") is False else "DRIFT",
            f"has_actions={claims.get('has_actions')}",
        )
    )
    teams = forgejo_get("/orgs/TauCetiProject/teams?limit=50", token)
    assert isinstance(teams, list)
    names = {team["name"] for team in teams}
    results.append(
        Result(
            "forgejo",
            "org teams",
            "OK" if names == EXPECTED_FORGEJO_TEAMS else "DRIFT",
            ", ".join(sorted(names)),
        )
    )
    for team in teams:
        expected = EXPECTED_FORGEJO_TEAM_REPOS.get(team["name"])
        if expected is None:
            continue
        repos = forgejo_get(f"/teams/{team['id']}/repos?limit=50", token)
        assert isinstance(repos, list)
        got = sorted(repo["full_name"] for repo in repos)
        results.append(
            Result(
                "forgejo",
                f"team {team['name']} repositories",
                "OK" if got == expected and not team.get("includes_all_repositories") else "DRIFT",
                ", ".join(got) or "(none)",
            )
        )
    protections = forgejo_get("/repos/TauCetiProject/TauCeti/branch_protections", token)
    assert isinstance(protections, list)
    main = next((rule for rule in protections if rule.get("rule_name") == "main"), None)
    pushers = (main or {}).get("push_whitelist_usernames") or []
    results.append(
        Result(
            "forgejo",
            "TauCeti main push allowlist",
            "OK"
            if main and main.get("enable_push_whitelist") and pushers == EXPECTED_FORGEJO_MAIN_PUSHERS
            else "DRIFT",
            ", ".join(pushers) or "(no main rule)",
        )
    )
    return results


# --- GitHub -----------------------------------------------------------------------------------


def gh_json(path: str) -> object | None:
    try:
        proc = run(["gh", "api", path])
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return json.loads(proc.stdout)


SNAPSHOT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "docs", "production-config", "github")
# Fields GitHub adds to a GET that a POST or PUT neither takes nor needs.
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
}


def strip_volatile(value: object) -> object:
    if isinstance(value, dict):
        return {key: strip_volatile(item) for key, item in value.items() if key not in VOLATILE}
    if isinstance(value, list):
        return [strip_volatile(item) for item in value]
    return value


def snapshot_paths() -> list[tuple[str, str]]:
    """(snapshot file, API path) for every recorded ruleset, branch protection and Actions policy."""
    pairs = []
    for name in sorted(os.listdir(SNAPSHOT_DIR)):
        parts = name.removesuffix(".json").split(".")
        if len(parts) == 3 and parts[1] == "ruleset":
            pairs.append((name, f"repos/{GITHUB_ORG}/{parts[0]}/rulesets/{parts[2]}"))
        elif len(parts) == 2 and parts[1] == "main-protection":
            pairs.append((name, f"repos/{GITHUB_ORG}/{parts[0]}/branches/main/protection"))
        elif len(parts) == 2 and parts[0] == "org-actions-policy":
            pairs.append((name, f"orgs/{GITHUB_ORG}/actions/policies/{parts[1]}"))
    return pairs


def check_github() -> list[Result]:
    results = []
    for name, path in snapshot_paths():
        live = gh_json(path)
        if live is None:
            results.append(Result("github", name, "DRIFT", f"GET {path} failed: deleted, or gh lacks access"))
            continue
        with open(os.path.join(SNAPSHOT_DIR, name)) as handle:
            recorded = json.load(handle)
        same = strip_volatile(live) == strip_volatile(recorded)
        results.append(Result("github", name, "OK" if same else "DRIFT", "matches" if same else f"live {path} differs"))
    roadmap = gh_json(f"repos/{GITHUB_ORG}/TauCetiRoadmap")
    if not isinstance(roadmap, dict):
        results.append(Result("github", "TauCetiRoadmap auto-merge", "SKIP", "gh api failed"))
    else:
        results.append(
            Result(
                "github",
                "TauCetiRoadmap auto-merge",
                "OK" if roadmap.get("allow_auto_merge") else "DRIFT",
                f"allow_auto_merge={roadmap.get('allow_auto_merge')}",
            )
        )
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
    path = os.path.expanduser(
        os.path.join(os.environ.get("TAUCETI_FLEET_CONFIG", "~/.config/tauceti-fleet"), "inventory.json")
    )
    try:
        with open(path) as handle:
            inventory = json.load(handle)
    except (OSError, json.JSONDecodeError) as error:
        return Result("hosts", "fleet inventory.json", "SKIP", f"{path}: {type(error).__name__}")
    duplicates = duplicate_hosts(inventory)
    return Result(
        "hosts",
        "fleet inventory.json: one entry per host",
        "DRIFT" if duplicates else "OK",
        "; ".join(duplicates) or f"{len(inventory)} entries",
    )


def check_hosts() -> list[Result]:
    results = [check_fleet_inventory()]
    for host in ALL_HOSTS:
        try:
            proc = ssh(
                host,
                "ls ~/.config/systemd/user/tauceti*.d/*.conf /etc/systemd/system/tauceti*.d/*.conf 2>/dev/null;"
                " echo ---; systemctl --user is-enabled lake-cache-dedupe.timer 2>/dev/null;"
                " echo ---; jq -r '(.worker_env // {}) | keys[]' ~/.config/tauceti-fleet/host.json 2>/dev/null",
            )
        except subprocess.TimeoutExpired:
            results.append(Result("hosts", host, "SKIP", "ssh timed out"))
            continue
        if proc.stdout.count("---") < 2:
            results.append(Result("hosts", host, "SKIP", "ssh failed"))
            continue
        dropins, dedupe, env_text = (part.strip() for part in proc.stdout.split("---", 2))
        results.append(
            Result(
                "hosts",
                f"{host} systemd drop-ins on tauceti units",
                "DRIFT" if dropins else "OK",
                ", ".join(path.split("/systemd/")[-1] for path in dropins.split()) or "none",
            )
        )
        if dedupe in ("enabled", "static", "linked"):
            results.append(Result("hosts", f"{host} hand-installed lake-cache-dedupe.timer", "DRIFT", dedupe))
        if host in WORKER_HOSTS:
            names = set(env_text.split())
            expected = EXPECTED_WORKER_ENV | EXPECTED_WORKER_ENV_BY_HOST.get(host, set())
            unexpected = sorted(names - expected)
            results.append(
                Result(
                    "hosts",
                    f"{host} worker env names (host.json worker_env)",
                    "DRIFT" if unexpected else "OK",
                    f"unrecorded: {', '.join(unexpected)}" if unexpected else f"{len(names)} names as recorded",
                )
            )
    return results


CHECKS: dict[str, Callable[[], list[Result]]] = {
    "cloudflare": lambda: [check_cache_lifecycle()],
    "forgejo": check_forgejo,
    "github": check_github,
    "hosts": check_hosts,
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
        try:
            results = CHECKS[area]()
        except Exception as error:  # one unreachable service must not hide the other areas
            results = [Result(area, "all", "SKIP", f"{type(error).__name__}: {error}")]
        for result in results:
            drift |= result.status == "DRIFT"
            print(f"{result.status:5} {result.area:10} {result.name}: {result.detail}")
    return 1 if drift else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
