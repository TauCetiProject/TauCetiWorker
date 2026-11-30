"""Dated `main-YYYY-MM-DD` tags on TauCeti commits that are nightly-verified and security-audited.

A candidate is a nightly run of TauCeti's `nightly-verify-schedule.yml` on `main` that concluded
`success` with its `snapshot-candidate` job green: the clean from-source build of the commit that
was main's head when the run was created passed its audits and published to the trusted cache
channel. Its date is the run's UTC creation date. The candidate is tagged `main-<date>` once its
commit also lies on main's first-parent history at or behind the protected `security-audit`
cursor; a lagging audit tags late and keeps the nightly's date.

The security-audit pool evaluates this on its passes (each cursor advance, and every
`INTERVAL` seconds, which catches a nightly finishing behind a cursor that is already ahead).
Tags are annotated, name the nightly run and the cursor commit, are created only as the
security-audit GitHub App and are never moved or deleted. A date already tagged is final; a
commit already tagged, or behind an earlier date's tag, is not new and gets no tag. Without the
App configured nothing is tagged: the selected personal account never pushes these.
"""

from __future__ import annotations

import os
import re
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import security_audit as sa
from .config import NoProgress, log
from .constants import TAUCETI

WORKFLOW = "nightly-verify-schedule.yml"
WORKFLOW_PATH = f".github/workflows/{WORKFLOW}"
CANDIDATE_JOB = "snapshot-candidate"
# Nightlies older than this are not tagged however far the audit later reaches (README.md).
WINDOW_DAYS = 30
INTERVAL = 900
MAX_PAGES = 20
# A rate-limited or failing check waits this long, on its own clock: it never defers the audit.
BACKOFF = 3600
TAG = re.compile(r"main-(\d{4}-\d{2}-\d{2})")
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")

# Run id and attempt -> whether its candidate job passed. A completed attempt never changes.
_jobs_seen: dict[tuple[int, int], bool] = {}


def remote_tags() -> dict[str, str]:
    """Every `main-*` tag on TauCeti, as the commit it names (annotated tags peeled)."""
    p = subprocess.run(
        ["git", "ls-remote", "--", sa.REMOTE, "refs/tags/main-*"],
        env=sa.git_env(),
        capture_output=True,
        text=True,
        timeout=120,
    )
    if p.returncode:
        raise NoProgress(f"snapshot tags: git ls-remote failed: {p.stderr.strip()}")
    direct, peeled = {}, {}
    for line in p.stdout.splitlines():
        sha, _, ref = line.partition("\t")
        if not sa.SHA.fullmatch(sha) or not ref.startswith("refs/tags/"):
            raise NoProgress("snapshot tags: unreadable tag listing")
        name = ref.removeprefix("refs/tags/")
        if name.endswith("^{}"):
            peeled[name[:-3]] = sha
        else:
            direct[name] = sha
    return {name: peeled.get(name, sha) for name, sha in direct.items()}


def listed_runs(oldest: str) -> list[dict]:
    """Every successful run on main created since `oldest`, all pages (toolchain-tag runs included)."""
    runs: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        listing = sa.api(
            f"repos/{TAUCETI}/actions/workflows/{WORKFLOW}/runs"
            f"?branch=main&status=success&created=%3E%3D{oldest}&per_page=100&page={page}",
            as_app=True,
        )
        batch = listing.get("workflow_runs", []) if isinstance(listing, dict) else []
        runs.extend(batch)
        if len(batch) < 100:
            return runs
    raise NoProgress(f"snapshot tags: more than {MAX_PAGES} pages of nightly runs since {oldest}")


def candidates(now: datetime | None = None) -> list[dict]:
    """Nightly runs of main whose clean build passed and published, newest first."""
    now = now or datetime.now(UTC)
    oldest = (now - timedelta(days=WINDOW_DAYS)).date().isoformat()
    found = []
    for run in listed_runs(oldest):
        created = str(run.get("created_at", ""))[:10]
        sha = str(run.get("head_sha", ""))
        if (
            run.get("event") not in ("schedule", "workflow_dispatch")
            or run.get("head_branch") != "main"
            or run.get("path") != WORKFLOW_PATH
            or run.get("status") != "completed"
            or run.get("conclusion") != "success"
            or str((run.get("head_repository") or {}).get("full_name", "")).lower() != TAUCETI.lower()
            or not DATE.fullmatch(created)
            or created < oldest
            or not sa.SHA.fullmatch(sha)
        ):
            continue
        key = (int(run["id"]), int(run.get("run_attempt") or 1))
        if key not in _jobs_seen:
            jobs = sa.api(f"repos/{TAUCETI}/actions/runs/{key[0]}/attempts/{key[1]}/jobs?per_page=100", as_app=True)
            _jobs_seen[key] = any(
                job.get("name") == CANDIDATE_JOB and job.get("conclusion") == "success"
                for job in (jobs.get("jobs", []) if isinstance(jobs, dict) else [])
            )
        if _jobs_seen[key]:
            found.append({"date": created, "sha": sha, "run": run.get("html_url") or "", "created": run["created_at"]})
    return sorted(found, key=lambda c: c["created"], reverse=True)


def plan(found: list[dict], tags: dict[str, str], audited: list[str]) -> list[dict]:
    """The tags to create, oldest date first.

    `audited` is the cursor's first-parent history, oldest first: exactly the commits that are on
    main's first-parent history at or behind the cursor. Each untagged date gets the newest of its
    candidates the audit covers, if that commit is new: not already tagged, and after the commit of
    every earlier date's tag."""
    position = {sha: i for i, sha in enumerate(audited)}
    dated = {m.group(1): sha for name, sha in tags.items() if (m := TAG.fullmatch(name))}
    tagged = set(dated.values())
    wanted = []
    for date in sorted({c["date"] for c in found}):
        if date in dated:
            continue
        floor = max((position.get(sha, -1) for d, sha in dated.items() if d < date), default=-1)
        for c in found:  # Newest first.
            if c["date"] == date and c["sha"] in position and c["sha"] not in tagged and position[c["sha"]] > floor:
                wanted.append({**c, "tag": f"main-{date}"})
                dated[date] = c["sha"]
                tagged.add(c["sha"])
                break
    return wanted


def message(candidate: dict, cursor: str) -> str:
    return (
        f"{candidate['tag']}: nightly-verified, security-audited snapshot of main\n\n"
        f"Commit {candidate['sha']} was main's head when this nightly verification was created on "
        f"{candidate['date']} (UTC). It built from source with no cached TauCeti output, passed its "
        "build audits and published to the trusted cache channel, and it lies on main's first-parent "
        "history at or behind the security-audit cursor.\n\n"
        f"Nightly run: {candidate['run']}\n"
        f"Security-audit cursor: {cursor}\n"
    )


def audited_history(repo: Path) -> tuple[str, list[str]]:
    """The cursor, freshly read and validated against main, and its first-parent history."""
    cursor, main = sa.remote_sha(sa.CURSOR), sa.remote_sha(os.environ.get("TAUCETI_BASE_BRANCH", "main"))
    sa.refresh(repo, cursor, main)
    sa.validate_history(repo, cursor, main)  # The cursor is on main's first-parent history.
    return cursor, sa.git(repo, "rev-list", "--first-parent", "--reverse", cursor).decode().split()


def push(repo: Path, candidate: dict) -> str | None:
    """Create one tag after re-reading every ref it depends on. The new tag object, or None."""
    name, sha = candidate["tag"], candidate["sha"]
    cursor, audited = audited_history(repo)
    tags = remote_tags()
    if not plan([candidate], tags, audited):
        log(f"snapshot tags: {name} no longer applies to {sha[:12]} on fresh refs; not tagged")
        return None
    tag = sa.api(
        f"repos/{TAUCETI}/git/tags",
        method="POST",
        as_app=True,
        body={"tag": name, "message": message(candidate, cursor), "object": sha, "type": "commit"},
    )
    if (
        not isinstance(tag, dict)
        or not sa.SHA.fullmatch(str(tag.get("sha", "")))
        or (tag.get("object") or {}).get("sha") != sha
    ):
        raise NoProgress(f"snapshot tags: GitHub returned an unexpected tag object for {name}")
    try:
        sa.api(
            f"repos/{TAUCETI}/git/refs",
            method="POST",
            as_app=True,
            body={"ref": f"refs/tags/{name}", "sha": tag["sha"]},
        )
    except NoProgress:
        if remote_tags().get(name) == sha:
            return None  # Another pass created it first: the same commit, nothing to do.
        raise
    if remote_tags().get(name) != sha:
        raise NoProgress(f"snapshot tags: {name} could not be confirmed on {sha}")
    return tag["sha"]


def run(work: Path, repo: Path) -> list[str]:
    """Create every tag now due; the names created. Raises NoProgress on a GitHub failure."""
    if sa.app_dir() is None:
        return []
    found = candidates()
    if not found:
        return []
    _, audited = audited_history(repo)
    created = []
    for candidate in plan(found, remote_tags(), audited):
        tag = push(repo, candidate)
        if tag is None:
            continue
        sa.record(
            work / "ledger.jsonl",
            {"snapshot_tag": candidate["tag"], "commit": candidate["sha"], "tag_object": tag, "run": candidate["run"]},
        )
        log(f"snapshot tags: tagged {candidate['sha'][:12]} {candidate['tag']} ({candidate['run']})")
        created.append(candidate["tag"])
    return created
