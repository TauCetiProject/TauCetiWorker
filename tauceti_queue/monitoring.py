"""Prepared public queue observations. The publisher never writes the controller's database.

Run as an independent sidecar with ``python -m tauceti_queue.monitoring``. Only the
allowlisted projection leaves this process; neither HTTP viewers nor publication failures
run a controller operation, inspect GitHub, or change admissions.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import math
import os
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.request
from contextlib import ExitStack, closing
from datetime import UTC, datetime
from pathlib import Path

from . import repair_stall, stuck_heads, task_progress
from .monitoring_protocol import PublicationRejected, PublisherIdentity, ResyncRequired, SnapshotPublisher, encode

SCHEMA = "tauceti.operations.queue/v1"
LIMIT = 20_000
# Terminal inputs kept beside every live one; older inputs remain only as their members' detail.
TERMINAL_INPUTS = 5000
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
SHA = re.compile(r"[0-9a-f]{40}\Z")
MAX_BYTES = 2_000_000
BUILD_TAIL_BYTES = 64_000
# The public observation's conditions are bounded (100); stuck heads take at most this many.
STUCK_LISTED = 30
MAX_CONDITIONS = 100
# The live projection's encoded size target, inside the receiver's 15 MB snapshot budget.
PROJECTION_BUDGET = 12_000_000
DETAIL = ("members", "attempts", "tasks", "events")
# An open task's claim history (docs/queue/monitoring.md, "Open task attempts"): its newest releases
# shown, the open tasks summarized, and the release reasons published by name. A release reason is
# the worker's or controller's code; any other text (the release API takes a string) is "other".
RECENT_RELEASES = 5
HISTORY_TASKS = 100
RELEASE_REASONS = frozenset(
    {
        # The repair worker's (tauceti_queue/repair_task.py, RELEASE_REASONS) and its default.
        "artifacts_unavailable",
        "inference_unavailable",
        "agent_launch_failed",
        "agent_failed",
        "push_failed",
        "submission_unavailable",
        "worker-stopped",
        "prepared_clean",
        "released",
        # The controller's own (tauceti_queue/controller.py).
        "submitted",
        "superseded",
        "expired",
        "restart",
        "policy-changed",
        "repair-checkpoint",
        "source-failure-refresh",
        "batch-moved",
        "conflict",
        "rebased",
        "clean",
        "error",
        "landed",
    }
)
# A release that delivered work rather than giving up on it.
DELIVERED = frozenset({"submitted", "repair-checkpoint"})


def iso(value):
    return datetime.fromtimestamp(value, UTC).isoformat().replace("+00:00", "Z") if value is not None else None


def text(value, limit=300):
    if not isinstance(value, str):
        return ""  # Never stringify an unexpected private object in a display field.
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", value)[:limit]


def worker_alias(value):
    return "queue-worker-" + hashlib.sha256((value if isinstance(value, str) else "unknown").encode()).hexdigest()[:12]


def numeric(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def json_read(path, limit=MAX_BYTES):
    with Path(path).open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("observation exceeds limit")
    return json.loads(data)


def public_url(repo, kind, identity):
    if not REPO.fullmatch(repo):
        raise ValueError("invalid repository")
    if kind == "commit" and not SHA.fullmatch(str(identity or "")):
        return None
    if kind in ("pull", "actions/runs") and not str(identity or "").isdigit():
        return None
    return f"https://github.com/{repo}/{kind}/{identity}"


class CommitFacts:
    """Cache immutable commit metadata; bounded batch reads happen only in the sidecar."""

    def __init__(self, clone):
        self.clone = clone
        self.cache = {}
        self.policy_cache = {}

    def dispatch_config(self, revision):
        """Read only allowlisted policy from an immutable, already-local commit."""
        if self.clone is None or not isinstance(revision, str) or not SHA.fullmatch(revision):
            return None
        if revision in self.policy_cache:
            return self.policy_cache[revision]
        args = ["git", "-C", str(self.clone), "cat-file"]
        env = dict(os.environ, GIT_NO_LAZY_FETCH="1")
        spec = revision + ":tauceti.toml"
        try:
            size = subprocess.run([*args, "-s", spec], capture_output=True, check=True, timeout=1, env=env)
            if not size.stdout.strip().isdigit() or not 0 < int(size.stdout) <= 65536:
                return None
            result = subprocess.run([*args, "blob", spec], capture_output=True, check=True, timeout=1, env=env)
            config = tomllib.loads(result.stdout.decode())["services"]["fleet"]
            cap = config["namespace_build_cap"]
            if type(cap) is not int or not 0 <= cap <= 10000:
                return None
            for order in (config["pr_order"], config["staging_order"]):
                if (
                    not isinstance(order, list)
                    or not 0 < len(order) <= 20
                    or any(
                        not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,59}", name) for name in order
                    )
                    or len(set(order)) != len(order)
                ):
                    return None
            value = {
                "repository": "TauCetiProject/TauCeti",
                "revision": revision,
                "namespace_build_cap": cap,
                "pr_order": config["pr_order"],
                "staging_order": config["staging_order"],
            }
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            return None
        self.policy_cache[revision] = value
        if len(self.policy_cache) > 128:
            del self.policy_cache[next(iter(self.policy_cache))]
        return value

    def _read(self, shas):
        requested = sorted(s for s in shas if SHA.fullmatch(s))[:2000]
        if not requested:
            return {}
        args = ["git", "-C", str(self.clone), "cat-file"]
        checked = subprocess.run(
            [*args, "--batch-check"],
            input="".join(s + "\n" for s in requested),
            text=True,
            capture_output=True,
            check=True,
            timeout=15,
        )
        selected, size = [], 0
        for line in checked.stdout.splitlines():
            fields = line.split()
            if len(fields) != 3 or fields[1] != "commit" or not fields[2].isdigit():
                continue
            length = int(fields[2])
            if length <= 65536 and size + length <= 8_000_000:
                selected.append(fields[0])
                size += length
        result = subprocess.run(
            [*args, "--batch"],
            input="".join(s + "\n" for s in selected).encode(),
            capture_output=True,
            check=True,
            timeout=15,
        )
        data, offset, records = result.stdout, 0, {}
        while offset < len(data):
            end = data.index(b"\n", offset)
            header = data[offset:end].decode().split()
            offset = end + 1
            if len(header) != 3:
                continue
            length = int(header[2])
            body = data[offset : offset + length].decode(errors="replace")
            offset += length + 1
            headers, _, message = body.partition("\n\n")
            records[header[0]] = {
                "tree": next((s[5:] for s in headers.splitlines() if s.startswith("tree ")), None),
                "parent": next((s[7:] for s in headers.splitlines() if s.startswith("parent ")), None),
                "already_landed": bool(
                    re.search(
                        r"^Landed on main as [0-9a-f]{40} outside the queue; nothing left to apply\.$", message, re.M
                    )
                ),
            }
        return records

    def observe(self, members):
        if self.clone is None:
            return self.cache
        missing = {m["commit_sha"] for m in members if m["commit_sha"] and m["commit_sha"] not in self.cache}
        try:
            commits = self._read(missing)
            parents = self._read({v["parent"] for v in commits.values() if v["parent"]})
        except (OSError, ValueError, subprocess.SubprocessError):
            return self.cache  # Unknown remains retryable on the next pass.
        for sha, value in commits.items():
            parent = parents.get(value["parent"])
            if parent is not None:
                self.cache[sha] = {"empty": value["tree"] == parent["tree"], "already_landed": value["already_landed"]}
        return self.cache


def verified_worker_alive(value, root, *, proc=Path("/proc")):
    """Positive local liveness evidence only; False means unverified, never dead."""
    pid, started = value.get("pid"), numeric(value.get("started_at"))
    if type(pid) is not int or not 0 < pid < 2**31 or started is None:
        return False
    try:
        if not isinstance(value.get("root"), str) or Path(value["root"]).resolve() != Path(root).resolve():
            return False
        process = proc / str(pid)
        if process.stat().st_uid != os.getuid():
            return False
        with (process / "cmdline").open("rb") as stream:
            command = stream.read(65_537)
        if len(command) > 65_536 or b"tauceti_queue.repair_task" not in command.split(b"\0"):
            return False
        with (process / "stat").open() as stream:
            record = stream.read(4097)
        if len(record) > 4096:
            return False
        ticks = int(record[record.rfind(")") + 2 :].split()[19])
        if ticks < 0:
            return False
        born = time.time() - time.clock_gettime(time.CLOCK_BOOTTIME) + ticks / os.sysconf("SC_CLK_TCK")
        # The process must predate this worker session. An unrelated/reused PID
        # or inaccessible evidence leaves the old checkpoint visibly dated.
        return born <= started <= time.time() + 5
    except (OSError, ValueError, IndexError, AttributeError):
        return False


def workers(roots, *, claims=(), task_states=None, captured=None):
    captured = time.time() if captured is None else captured
    task_states = task_states or {}
    result = []
    for index, root in enumerate(roots):
        try:
            value = json_read(Path(root) / "worker.json")
            alias = worker_alias(value.get("worker"))
            alive = verified_worker_alive(value, root)
            active = [c for c in claims if worker_alias(c.get("worker")) == alias and c.get("expires_at", 0) > captured]
            phase = next((p for c in active if (p := task_states.get(c.get("task_id"), {}).get("state"))), None)
            state = text(value.get("state"), 40)
            live_phase = phase in {
                "building",
                "freezing_cache_outputs",
                "auditing",
                "audit_import",
                "audit_duplicates",
                "audit_axioms",
                "environment_lint",
            }
            if live_phase:
                state = phase
            elif alive:
                checkpoint_age = captured - (numeric(value.get("updated_at")) or 0)
                if phase:
                    state = text("alive / " + phase, 40)
                elif active or not -5 <= checkpoint_age <= 60:
                    state = "alive; task state unknown"
                else:
                    state = text("alive / " + state, 40)
            result.append(
                {
                    "id": alias,
                    "state": state,
                    "observed_at": iso(captured if alive or live_phase else numeric(value.get("updated_at"))),
                    "started_at": iso(numeric(value.get("started_at"))),
                    "tasks": numeric(value.get("tasks")),
                    "errors": numeric(value.get("errors")),
                    # Never copy last_error, root, environment, private paths or command lines.
                    "coverage": "observed",
                }
            )
        except (OSError, ValueError, TypeError):
            result.append({"id": f"worker-{index + 1}", "coverage": "unavailable", "observed_at": None})
    return result


class BuildObservations:
    """Numeric observations of existing local build logs, never log excerpts or verdicts."""

    def __init__(self):
        self.cache = {}

    def observe(self, directory, phase, token, captured, phase_at):
        stage, name = {
            "sources_ready": ("preparation", "prepare-build.log"),
            "artifacts_ready": ("preparation", "prepare-build.log"),
            "verifying": ("verification", "verify-build.log"),
            "agent_running": ("streaming", "stream-build.log"),
        }.get(phase, (None, None))
        if name is None:
            return None
        path = directory / "logs" / name
        if stage == "preparation" and directory.name.isdigit():
            # Scripted preparation streams here while the checkpoint is artifacts_ready.
            # The logs/ copy is only written after the build ends. Derive the path from the
            # trusted task directory rather than reading a path out of candidate contents.
            worktree = directory.parent.parent / "worktrees" / f"task-{directory.name}"
            live = worktree / ".tauceti-repair" / "build.log"
            if not worktree.is_symlink() and not live.parent.is_symlink() and live.exists():
                path = live
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            with os.fdopen(descriptor, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or (phase_at is not None and info.st_mtime < phase_at):
                    return None
                offset = max(0, info.st_size - BUILD_TAIL_BYTES)
                stream.seek(offset)
                tail = stream.read(BUILD_TAIL_BYTES)
                if offset:
                    tail = tail.partition(b"\n")[2]  # Never parse a truncated line as a counter.
            matches = re.findall(rb"\[(\d{1,9})/(\d{1,9})\]|Build completed successfully \((\d{1,9}) jobs\)", tail)
            counters = [(int(done), int(done)) if done else (int(a), int(b)) for a, b, done in matches]
            valid = [(a, b) for a, b in counters if 0 <= a <= b and b > 0]
            if not valid:
                return None
            completed, total = valid[-1]
            identity = (info.st_dev, info.st_ino, token, phase_at)
            key = (str(directory), stage)
            previous = self.cache.get(key)
            last_progress = None
            if previous and previous[0] == identity and info.st_size >= previous[1] and completed >= previous[2]:
                last_progress = captured if completed > previous[2] else previous[3]
            self.cache[key] = (identity, info.st_size, completed, last_progress)
            if len(self.cache) > 1000:
                self.cache = dict(list(self.cache.items())[-500:])
            return {
                "stage": stage,
                "completed_tasks": completed,
                "total_tasks": total,
                "sampled_at": iso(captured),
                "log_updated_at": iso(info.st_mtime),
                "last_progress_at": iso(last_progress),
            }
        except (OSError, ValueError, OverflowError):
            return None


def task_binding_fields(task):
    """Project SQL identity metadata independently of optional worker progress."""
    try:
        row = json.loads(task.get("task_binding", "{}"))
        return {} if row == {} else {"task_binding": task_progress.binding_record(row)}
    except (ValueError, TypeError):
        return {"task_binding": None, "identity_coverage": "invalid"}


class TaskObservations:
    """Bounded cached projection of trusted worker checkpoints/outcomes."""

    def __init__(self):
        self.cache = {}
        self.builds = BuildObservations()

    def observe(self, roots, tasks, *, claims=(), observed_at=None):
        result = {}
        observed_at = time.time() if observed_at is None else observed_at
        for task in sorted(tasks, key=lambda t: (t["state"] != "open", -t["id"]))[:100]:
            try:
                raw_binding = json.loads(task.get("task_binding", "{}"))
                expected_binding = None if raw_binding == {} else task_progress.binding_record(raw_binding)
            except (ValueError, TypeError):
                continue
            candidates = []
            for root in roots:
                directory = Path(root) / "tasks" / str(task["id"])
                try:
                    progress = directory / task_progress.FILENAME
                    try:
                        progress_stat = progress.stat()
                    except FileNotFoundError:
                        progress_stat = None
                    checkpoint = directory / "task.json"
                    outcome = directory / "outcome.json"
                    fingerprint = (
                        ("progress", progress_stat.st_mtime_ns, progress_stat.st_ino)
                        if progress_stat is not None
                        else (
                            "legacy",
                            checkpoint.stat().st_mtime_ns,
                            outcome.stat().st_mtime_ns if outcome.exists() else None,
                        )
                    )
                    key = (str(directory), json.dumps(expected_binding, sort_keys=True))
                    if self.cache.get(key, (None,))[0] != fingerprint:
                        if progress_stat is not None:
                            record = json_read(progress)
                        else:
                            # Trusted legacy files have no task-size ceiling. This compatibility
                            # path uses memory proportional to their size; new workers avoid it.
                            with checkpoint.open() as stream:
                                raw = json.load(stream)
                            if outcome.exists():
                                with outcome.open() as stream:
                                    final = json.load(stream)
                            else:
                                final = raw.get("outcome") or raw
                            record = task_progress.summarize(raw, final)
                        if str(record.get("task_id")) != str(task["id"]):
                            self.cache[key] = (fingerprint, None, None)
                            continue
                        observation = task_progress.public(record)
                        if observation.get("task_binding") != expected_binding:
                            self.cache[key] = (fingerprint, None, None)
                            continue
                        binding = record.get("claim_token")
                        self.cache[key] = (fingerprint, observation, binding if isinstance(binding, str) else None)
                    if self.cache[key][1] is not None:
                        candidates.append((*self.cache[key][1:], directory))
                except (OSError, ValueError, TypeError, AttributeError):
                    continue
            if candidates:
                # Parallel workers may release one attempt while another still
                # holds this task. Tokens bind checkpoints to the current lease
                # locally; only the sanitized observation leaves the exporter.
                live_tokens = (
                    {
                        claim["token"]
                        for claim in claims
                        if claim.get("task_id") == task["id"] and claim.get("expires_at", 0) > observed_at
                    }
                    if task["state"] == "open"
                    else set()
                )
                selected = max(candidates, key=lambda item: (item[1] in live_tokens, item[0]["observed_at"] or ""))
                observation, token, directory = selected
                phase_at = (
                    datetime.fromisoformat(observation["observed_at"]).timestamp()
                    if observation["observed_at"]
                    else None
                )
                build = (
                    self.builds.observe(directory, observation["state"], token, observed_at, phase_at)
                    if task["state"] == "open"
                    else None
                )
                # The binding only matches a checkpoint to its task; the task record publishes it.
                public = {key: value for key, value in observation.items() if key != "task_binding"}
                result[task["id"]] = public | ({"build": build} if build else {})
                if task["state"] == "open" and token in live_tokens:
                    from . import task_activity

                    activity = task_activity.public(directory, token, observed_at)
                    if activity:
                        result[task["id"]].pop("build", None)
                        result[task["id"]].update(activity)
        if len(self.cache) > 1000:
            self.cache = dict(list(self.cache.items())[-500:])
        return result


def claim_history(rows, tasks):
    """Each open task's claims, submissions and newest releases, for telling a working repair from a
    looping one. Two indexed reads per snapshot, both bounded to the open tasks' batches: the
    released claims (`claims_batch`) and the newest submission time (`submissions_task`). SQLite
    counts the releases and keeps each task's newest RECENT_RELEASES, with a reason outside
    RELEASE_REASONS already replaced by "other", so a long history or a long worker-supplied reason
    never reaches Python. Claim tokens, workers' release errors and submission reasons stay private."""
    open_tasks = [t for t in tasks if t["state"] == "open"][:HISTORY_TASKS]
    if not open_tasks:
        return {}
    ids = [t["id"] for t in open_tasks]
    batches = sorted({t["batch_id"] for t in open_tasks})
    marks = ",".join("?" * len(ids))
    batch_marks = ",".join("?" * len(batches))
    reasons = sorted(RELEASE_REASONS)
    delivered = sorted(DELIVERED)
    # Released claims of the open tasks, each with its task's lower bound: the newest submission,
    # else the task's opening. A release after that bound that delivered nothing counts.
    scope = (
        "SELECT c.id,c.task_id,c.created_at,c.released_at,c.release_reason,"
        "COALESCE(s.at,t.created_at) since FROM claims c JOIN tasks t ON t.id=c.task_id "
        f"LEFT JOIN (SELECT task_id,MAX(created_at) at FROM submissions WHERE task_id IN ({marks}) "
        "GROUP BY task_id) s ON s.task_id=c.task_id "
        f"WHERE c.batch_id IN ({batch_marks}) AND c.released_at IS NOT NULL AND c.task_id IN ({marks})"
    )
    params = (*ids, *batches, *ids)
    counted = rows(
        "SELECT task_id,SUM(CASE WHEN released_at>since AND COALESCE(release_reason,'') NOT IN ("
        + ",".join("?" * len(delivered))
        + ")THEN 1 ELSE 0 END) since_count FROM ("
        + scope
        + ") GROUP BY task_id",
        (*delivered, *params),
    )
    recent = rows(
        "SELECT task_id,created_at,released_at,reason FROM (SELECT task_id,created_at,released_at,"
        "CASE WHEN release_reason IN ("
        + ",".join("?" * len(reasons))
        + ") THEN release_reason ELSE 'other' END reason,"
        "ROW_NUMBER() OVER (PARTITION BY task_id ORDER BY released_at DESC,id DESC) n FROM ("
        + scope
        + ")) WHERE n<=? ORDER BY task_id,n",
        (*reasons, *params, RECENT_RELEASES),
    )
    submitted = {
        r["task_id"]: r["at"]
        for r in rows(
            f"SELECT task_id,MAX(created_at) at FROM submissions WHERE task_id IN ({marks}) GROUP BY task_id", ids
        )
    }
    since = {r["task_id"]: r["since_count"] for r in counted}
    by_task = {}
    for row in recent:
        by_task.setdefault(row["task_id"], []).append(row)
    result = {}
    for task in open_tasks:
        result[task["id"]] = {
            "claims": task["claims"],
            "submissions": task["submissions"],
            "last_submission_at": iso(submitted.get(task["id"])),
            # Releases since the newest submission (or the task's opening) that delivered nothing:
            # a looping repair's count.
            "releases_since_submission": int(since.get(task["id"]) or 0),
            "recent_releases": [
                {"reason": r["reason"], "claimed_at": iso(r["created_at"]), "released_at": iso(r["released_at"])}
                for r in by_task.get(task["id"], [])
            ],
        }
    return result


def project(
    database,
    *,
    status=None,
    worker_roots=(),
    facts=None,
    task_observations=None,
    public_repositories=("TauCetiProject/TauCeti",),
    clock=time.time,
):
    """One read-only SQLite snapshot; fixed field lists exclude claims' tokens and raw tasks."""
    status = status or {}
    public_repositories = {r for r in public_repositories if REPO.fullmatch(r)}
    with closing(sqlite3.connect(Path(database).resolve().as_uri() + "?mode=ro", uri=True)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")

        def rows(sql, params=()):
            return [dict(r) for r in conn.execute(sql, params)]

        if rows("SELECT key FROM settings WHERE key='source-ci:binding'"):
            # This projection's public allowlist and URLs identify GitHub names,
            # not qualified source repositories. Refuse rather than publishing
            # native records under an unrelated github.com owner/name.
            raise ValueError("source-bound queue requires a qualified public monitoring policy")

        captured = clock()
        public = sorted(public_repositories)
        in_public = "repository IN (" + ",".join("?" * len(public)) + ")" if public else "0"
        batches = rows(
            "SELECT id,repository,version,base,tip,state,sealed,created_at,sealed_at,landed_at,"
            "first_dispatch_at,pre_rebase_state,pre_rebase_tip,pre_rebase_onto,pre_rebase_prepared "
            "FROM batches ORDER BY CASE state WHEN 'head' THEN 0 WHEN 'open' THEN 1 ELSE 2 END,id DESC LIMIT ?",
            (LIMIT + 1,),
        )
        # Keep active work and a bounded 90-day terminal window. Historic totals
        # belong to the journal report, rather than an ever-growing live projection.
        terminal = [
            r
            for r in batches[:LIMIT]
            if r["state"] not in ("head", "open") and (r["landed_at"] or r["created_at"]) >= captured - 90 * 86400
        ][:500]
        active = [
            r for r in batches[:LIMIT] if r["state"] in ("head", "open") and r["repository"] in public_repositories
        ]
        terminal = [r for r in terminal if r["repository"] in public_repositories]
        # Only active members count toward the row limit; terminal batches then join newest first
        # while all of their members fit, so shortened history drops whole batches, never a
        # retained batch's members (docs/queue/monitoring.md).
        sizes = {r["batch_id"]: r["n"] for r in rows("SELECT batch_id,COUNT(*) n FROM members GROUP BY batch_id")}
        room = LIMIT - sum(sizes.get(r["id"], 0) for r in active)
        kept = []
        for row in terminal:
            if sizes.get(row["id"], 0) > room:
                break
            kept.append(row)
            room -= sizes.get(row["id"], 0)
        member_params = tuple(public)
        member_columns = (
            "SELECT m.id,m.batch_id,m.input_id,m.number,m.accepted_head,m.position,m.commit_sha,m.provenance,"
            "m.task_id,m.explanation,m.added_at,m.removed,m.removed_reason,m.no_repair,m.withdrawn,"
            # Each member's own input, however old, rather than only the inputs published below.
            "i.title,i.author,i.state input_state,i.approved_at,i.landed_at,i.landed_sha,i.reason "
            # Only a public input's detail, as for the published inputs.
            "FROM members m LEFT JOIN inputs i ON i.id=m.input_id AND "
            + ("i." + in_public if public else "0")
            + " WHERE m.batch_id IN "
        )

        def members_of(group, limit):
            if not group:
                return []
            ids = [r["id"] for r in group]
            sql = member_columns + "(" + ",".join("?" * len(ids)) + ") ORDER BY m.id DESC LIMIT ?"
            return rows(sql, (*member_params, *ids, limit))

        members = members_of(active, LIMIT + 1)
        members += members_of(kept, max(0, LIMIT + 1 - len(members)))
        # Rows past the limit are the oldest terminal batches unless active work alone exceeds it.
        batches_complete = len(batches) <= LIMIT or batches[LIMIT]["state"] not in ("head", "open")
        batches = active + kept
        live_inputs = rows(
            "SELECT id,repository,number,head_sha,title,author,state,approved_at,batch_id,landed_at,landed_sha,"
            f"no_repair,reason FROM inputs WHERE state IN ('waiting','reserved') AND {in_public} ORDER BY id DESC LIMIT ?",
            (*public, LIMIT + 1),
        )
        inputs = live_inputs + rows(
            "SELECT id,repository,number,head_sha,title,author,state,approved_at,batch_id,landed_at,landed_sha,"
            f"no_repair,reason FROM inputs WHERE state NOT IN ('waiting','reserved') AND {in_public} "
            "ORDER BY id DESC LIMIT ?",
            # The receiver accepts at most LIMIT records per collection; live inputs come first.
            (*public, max(0, min(TERMINAL_INPUTS, LIMIT - len(live_inputs)))),
        )
        # The exporter can start before the queue migrates an older ledger.
        columns = {r["name"] for r in rows("PRAGMA table_info(ci_attempts)")}
        dispatch_defaults = {
            "sent_at": "NULL",
            "dispatch_retry_at": "NULL",
            "request_id": "''",
            "dispatch_state": "'legacy'",
            "dispatch_error": "''",
            "dispatch_retryable": "1",
        }
        dispatch_columns = ",".join(
            name if name in columns else f"{default} AS {name}" for name, default in dispatch_defaults.items()
        )
        attempts = rows(
            "SELECT id,batch_id,batch_version,head_sha,base_sha,dispatched_at,"
            + dispatch_columns
            + ",run_id,run_attempt,"
            "run_status,run_conclusion,run_started_at,run_completed_at,runner_name,runner_labels,"
            "host,phases,last_progress_at,last_observed_at,outcome,verdicts,cancelled_at "
            "FROM ci_attempts ORDER BY id DESC LIMIT ?",
            (LIMIT + 1,),
        )
        task_columns = {r["name"] for r in rows("PRAGMA table_info(tasks)")}
        task_binding_column = "task_binding" if "task_binding" in task_columns else "'{}' AS task_binding"
        counters = ",".join(c if c in task_columns else f"NULL AS {c}" for c in ("claims", "submissions"))
        tasks = rows(
            "SELECT id,kind,batch_id,batch_version,state,created_at,resolved_at,resolution,"
            "ci_attempt_id," + counters + "," + task_binding_column + " FROM tasks ORDER BY id DESC LIMIT ?",
            (LIMIT + 1,),
        )
        claims = rows(
            "SELECT batch_id,task_id,operation,worker,created_at,expires_at,token FROM claims "
            "WHERE released_at IS NULL ORDER BY id DESC LIMIT 1001"
        )
        # Only tasks on a published batch, so the cap is spent on tasks the snapshot carries.
        published = {b["id"] for b in batches}
        history = claim_history(rows, [t for t in tasks[:LIMIT] if t["batch_id"] in published])
        events = rows("SELECT id,at,kind,batch_id FROM journal ORDER BY id DESC LIMIT 3001")
        observed_repositories = {
            r["repository"]
            for r in rows("SELECT DISTINCT repository FROM batches UNION SELECT DISTINCT repository FROM inputs")
        }
        outbox = (
            rows("SELECT kind,state,COUNT(*) count FROM outbox GROUP BY kind,state")
            if observed_repositories <= public_repositories
            else None
        )
        counts = {
            str(r["batch_id"]): r["size"]
            for r in rows("SELECT batch_id,COUNT(*) size FROM members WHERE removed=0 GROUP BY batch_id")
        }
        # Future explicit reduction events can identify a cause. Historical emptiness alone cannot.
        reductions = rows(
            "SELECT detail FROM journal WHERE kind='member-reduced-to-empty' ORDER BY id DESC LIMIT ?", (LIMIT,)
        )
    # Only active detail beyond the limit is missing: terminal history is shortened whole above.
    complete = {
        "batches": batches_complete,
        "members": len(members) <= LIMIT,
        "inputs": len(live_inputs) <= LIMIT,
        "attempts": len(attempts) <= LIMIT,
        "tasks": len(tasks) <= LIMIT,
    }
    truncated = not all(complete.values())
    complete["events"] = len(events) <= 3000
    del members[LIMIT:], attempts[LIMIT:], tasks[LIMIT:]
    if len(live_inputs) > LIMIT:
        inputs = live_inputs[:LIMIT] + inputs[len(live_inputs) :]
    known = facts.observe(members) if facts else {}
    reduced = set()
    for event in reductions:
        detail = json.loads(event["detail"])
        if isinstance(detail.get("commit"), str):
            reduced.add(detail["commit"])
    batch_map = {r["id"]: r for r in batches}
    task_progress = (
        task_observations.observe(
            worker_roots, [t for t in tasks if t["batch_id"] in batch_map], claims=claims, observed_at=captured
        )
        if task_observations
        else {}
    )
    member_records = []
    for row in members:
        item = {key: row[key] for key in ("title", "author", "approved_at", "landed_at", "landed_sha", "reason")}
        item["state"] = row["input_state"]
        batch = batch_map.get(row["batch_id"], {})
        repo = batch.get("repository")
        if not repo or not REPO.fullmatch(repo):
            continue
        commit = known.get(row["commit_sha"], {})
        disposition = "unknown"
        if commit.get("empty") is True:
            disposition = (
                "already_landed_empty"
                if commit.get("already_landed")
                else ("reduced_empty" if row["commit_sha"] in reduced else "empty_unknown")
            )
        elif commit.get("empty") is False:
            disposition = "agent_edited" if row["provenance"] == "edited" else "clean_replay"
        if (
            batch.get("state") == "landed"
            and item.get("state") == "cancelled"
            and not item.get("landed_sha")
            and not row["withdrawn"]
            and not row["removed"]
        ):
            disposition = "rejected_empty"
        elif row["withdrawn"] and item.get("state") == "cancelled" and item.get("reason") == "empty-commit":
            # Emptied by an adopted repair and sent back to its author at once (`_withdraw_member`).
            disposition = "withdrawn_empty"
        member_records.append(
            {
                "id": str(row["id"]),
                "repository": repo,
                "pr": str(row["number"]),
                "batch_id": str(row["batch_id"]),
                "batch_version": batch["version"],
                "position": row["position"],
                "accepted_head": row["accepted_head"],
                "commit": row["commit_sha"],
                "title": text(item.get("title")),
                "author": text(item.get("author")),
                "approved_at": iso(item.get("approved_at")),
                "inserted_at": iso(row["added_at"]),
                "landed_at": iso(item.get("landed_at")),
                "provenance": row["provenance"],
                "disposition": disposition,
                "empty": commit.get("empty"),
                "removed": bool(row["removed"]),
                "no_repair": bool(row["no_repair"]),
                "withdrawn": bool(row["withdrawn"]),
                "explanation": text(row["explanation"], 2000),
                "pr_url": public_url(repo, "pull", row["number"]),
                "commit_url": public_url(repo, "commit", row["commit_sha"]),
            }
        )
    attempt_records = []
    for row in attempts:
        repo = batch_map.get(row["batch_id"], {}).get("repository")
        if not repo:
            continue
        verdicts = json.loads(row["verdicts"])
        attempt_records.append(
            {
                "id": str(row["id"]),
                "batch_id": str(row["batch_id"]),
                "version": row["batch_version"],
                "candidate": row["head_sha"],
                "base": row["base_sha"],
                "run_id": str(row["run_id"]) if row["run_id"] else None,
                "run_attempt": row["run_attempt"],
                "status": row["run_status"],
                "conclusion": row["run_conclusion"],
                "outcome": row["outcome"],
                "dispatched_at": iso(row["dispatched_at"]),
                "sent_at": iso(row["sent_at"]),
                "dispatch_retry_at": iso(row["dispatch_retry_at"]),
                "request_id": text(row["request_id"], 64),
                "dispatch_state": text(row["dispatch_state"], 32),
                "dispatch_error": text(row["dispatch_error"], 100),
                "dispatch_retryable": bool(row["dispatch_retryable"]),
                "started_at": iso(row["run_started_at"]),
                "completed_at": iso(row["run_completed_at"]),
                "cancelled_at": iso(row["cancelled_at"]),
                "last_progress_at": iso(row["last_progress_at"]),
                "observed_at": iso(row["last_observed_at"]),
                "runner": text(row["runner_name"]),
                "labels": [text(x, 100) for x in json.loads(row["runner_labels"])[:30]],
                "url": public_url(repo, "actions/runs", row["run_id"]),
                "verdicts": {
                    k: {"state": text(v.get("state"), 30), "bound": v.get("bound") is True}
                    for k, v in verdicts.items()
                    if k in ("build", "scope", "bump-guard")
                },
                "phases": [
                    {
                        "name": text(p.get("name")),
                        "status": text(p.get("status"), 30),
                        "started_at": iso(p.get("started_at")),
                        "completed_at": iso(p.get("completed_at")),
                    }
                    for p in json.loads(row["phases"])[:100]
                ],
            }
        )
    public_batches = []
    for row in batches:
        if not REPO.fullmatch(row["repository"]):
            continue
        public_batches.append(
            {
                "id": str(row["id"]),
                "repository": row["repository"],
                "version": row["version"],
                "base": row["base"],
                "tip": row["tip"],
                "state": row["state"],
                "sealed": bool(row["sealed"]),
                "size": counts.get(str(row["id"]), 0),
                **{k: iso(row[k]) for k in ("created_at", "sealed_at", "landed_at", "first_dispatch_at")},
                "pre_rebase_state": row["pre_rebase_state"],
                "pre_rebase_tip": row["pre_rebase_tip"],
                "pre_rebase_onto": row["pre_rebase_onto"],
                "prepared_tip": row["pre_rebase_prepared"],
            }
        )
    service = status.get("service") or {}
    head = status.get("head") or {}
    hold = status.get("inference_hold") or {}
    conditions = []
    if head.get("stall") and head.get("id") in batch_map:
        conditions.append(
            {
                "kind": "task_unclaimed" if head["stall"].get("kind") == "task_unclaimed" else "build_silence",
                "since": iso(head["stall"].get("since")),
                "batch_id": str(head["id"]),
                "seconds": numeric(head["stall"].get("silence_seconds")),
            }
        )
    if hold:
        conditions.append({"kind": "inference_hold", "since": iso(hold.get("since"))})
    # Stalled repair and a head without progress (docs/queue/escalation.md, "Stalled repair"): their
    # start time and batch only; the findings and the agent's conclusion stay private.
    loop = status.get("loop_termination") or {}
    for stall in (loop.get("repair_stalls") or [])[:5]:
        if isinstance(stall, dict) and numeric(stall.get("since")) is not None and stall.get("batch_id") in batch_map:
            conditions.append(
                {
                    "kind": "repair_stalled",
                    "since": iso(stall["since"]),
                    "batch_id": str(stall.get("batch_id")),
                }
            )
    progress = loop.get("head_progress") or {}
    fingerprint = (progress.get("fingerprint") or [None]) if isinstance(progress, dict) else [None]
    if progress.get("alerted_at") and numeric(progress.get("since")) is not None and fingerprint[0] in batch_map:
        conditions.append(
            {"kind": "head_no_progress", "since": iso(progress["since"]), "batch_id": str(fingerprint[0])}
        )
    for alert in status.get("alerts") or []:
        kind = (
            "promotion_failed"
            if str(alert).startswith("promotion is failing")
            else "chain_invalid"
            if "submitted chain failed validation" in str(alert)
            else "source_condition"
        )
        if kind != "source_condition" or not any(
            x in str(alert)
            for x in (
                "build stalled",
                "inference hold",
                " unclaimed for ",
                stuck_heads.ALERT_TEXT,
                repair_stall.ALERT_TEXT,
                repair_stall.HEAD_ALERT_TEXT,
            )
        ):
            conditions.append({"kind": kind})
    # The CI recovery pass's stuck heads: one condition per listed head (since its last push), so the
    # public observation carries the count and the oldest age without naming private detail.
    stuck = status.get("stuck_heads") or {}
    if stuck.get("state") == "fresh" and numeric(stuck.get("observed_at")) is not None:
        markers = [{"kind": "stuck_heads_observed", "since": iso(stuck["observed_at"])}]
        if not stuck.get("complete"):
            markers.append({"kind": "stuck_heads_partial"})
        # The ingest accepts at most MAX_CONDITIONS: keep the markers and a truncation marker.
        del conditions[MAX_CONDITIONS - len(markers) - 1 :]
        room = max(0, min(STUCK_LISTED, MAX_CONDITIONS - len(conditions) - len(markers) - 1))
        listed = [h for h in (stuck.get("heads") or []) if numeric(h.get("last_push_at")) is not None][:room]
        conditions += markers + [{"kind": "stuck_head", "since": iso(h["last_push_at"])} for h in listed]
        if type(stuck.get("count")) is int and stuck["count"] > len(listed):
            conditions.append({"kind": "stuck_heads_truncated"})
    observation = {
        "schema": SCHEMA,
        "observed_at": iso(captured),
        "source_revision": text(service.get("revision"), 40),
        "canonical_sha": status.get("canonical_sha")
        if isinstance(status.get("canonical_sha"), str) and SHA.fullmatch(status["canonical_sha"])
        else None,
        "dispatch_config": facts.dispatch_config(status.get("canonical_sha"))
        if facts and "TauCetiProject/TauCeti" in public_repositories and hasattr(facts, "dispatch_config")
        else None,
        "coverage": "partial" if truncated else "observed",
        "truncated": truncated,
        "collection_complete": complete,
        "scope": {"repositories": sorted(public_repositories)},
        "service": {
            "revision": text(service.get("revision"), 40),
            "started_at": text(service.get("started_at"), 40),
            "mode": service.get("mode") if service.get("mode") in ("production", "shadow") else "unknown",
            "controller": service.get("controller")
            if service.get("controller") in ("running", "unavailable")
            else "unknown",
            "publication_enabled": service.get("publication_enabled")
            if type(service.get("publication_enabled")) is bool
            else None,
        },
        "status_observed_at": iso(numeric(service.get("now"))) or text(status.get("generated_at"), 40) or None,
        "conditions": conditions,
        "outbox": [{"kind": text(r["kind"], 60), "state": text(r["state"], 30), "count": r["count"]} for r in outbox]
        if outbox is not None
        else None,
        "settings": {
            k: v
            for k, v in (status.get("settings") or {}).items()
            if k
            in (
                "repair_concurrency",
                "stall_interval_seconds",
                "open_batch_limit",
                "sealed_successor_min_members",
                "prepare_min_members",
                "prepare_quiet_seconds",
                "prepare_open_batches",
                "pre_rebase_enabled",
                "prepare_pre_rebased",
                "parallel_check_enabled",
                "early_staging_enabled",
                "attested_landing_enabled",
            )
            and (type(v) is bool or numeric(v) is not None)
        },
        "batches": public_batches,
        "members": member_records,
        "attempts": attempt_records,
        "inputs": [
            {
                "id": str(r["id"]),
                "repository": r["repository"],
                "pr": str(r["number"]),
                "accepted_head": r["head_sha"],
                "state": r["state"],
                "batch_id": str(r["batch_id"]) if r["batch_id"] is not None else None,
                "title": text(r["title"]),
                "approved_at": iso(r["approved_at"]),
                "landed_at": iso(r["landed_at"]),
                "landed_commit": r["landed_sha"],
                "no_repair": bool(r["no_repair"]),
            }
            for r in inputs
        ],
        "tasks": [
            {
                **{
                    k: str(r[k]) if k in ("id", "batch_id", "ci_attempt_id") and r[k] is not None else r[k]
                    for k in ("id", "kind", "batch_id", "batch_version", "state", "resolution", "ci_attempt_id")
                },
                "created_at": iso(r["created_at"]),
                "resolved_at": iso(r["resolved_at"]),
                "progress": task_progress.get(r["id"], {"coverage": "unavailable", "observed_at": None}),
                **task_binding_fields(r),
                **({"claim_history": history[r["id"]]} if r["id"] in history else {}),
            }
            for r in tasks
            if r["batch_id"] in batch_map
        ],
        "claims": [
            {
                "batch_id": str(r["batch_id"]),
                "task_id": str(r["task_id"]) if r["task_id"] else None,
                "operation": text(r["operation"], 40),
                "worker": worker_alias(r["worker"]),
                "created_at": iso(r["created_at"]),
                "expires_at": iso(r["expires_at"]),
            }
            for r in claims[:1000]
            if r["batch_id"] in batch_map
        ],
        "events": [
            {
                "id": str(r["id"]),
                "at": iso(r["at"]),
                "kind": text(r["kind"], 80),
                "batch_id": str(r["batch_id"]) if r["batch_id"] is not None else None,
            }
            for r in events[:3000]
            if r["batch_id"] in batch_map
        ],
        "event_history_truncated": len(events) > 3000,
        "claim_history_truncated": len(claims) > 1000,
        "workers": workers(worker_roots, claims=claims, task_states=task_progress, captured=captured),
    }

    fit(observation)
    return observation


def fit(observation, budget=None):
    """Shrink an oversized projection to its byte budget: oldest terminal batches go first.

    Shortening terminal history is not partial coverage: the retained batch identities say which
    history the snapshot covers, and every record of a retained batch stays. Only extraordinary
    active-only overflow, which removes records of retained batches, is explicitly partial and
    marks those collections incomplete; it is never an admission change. Each record is encoded once: in
    compact JSON a list element costs its own encoding plus one separator, so the sum over removed
    records bounds the saving from above (by one byte per emptied list) and a removal never
    overshoots. Coverage flags change before the excess is measured, so their bytes count too.
    The whole observation is encoded again only to confirm each step.
    """
    budget = PROJECTION_BUDGET if budget is None else budget
    size = len(encode(observation))
    if size <= budget:
        return
    cost = {name: [len(encode(r)) + 1 for r in observation[name]] for name in ("batches", "inputs", *DETAIL)}
    while size > budget:
        # The step below removes at least one batch or 100 records, as the one-at-a-time loop did.
        excess = size - budget
        terminal = sorted(
            (i for i, b in enumerate(observation["batches"]) if b["state"] not in ("head", "open")),
            key=lambda i: int(observation["batches"][i]["id"]),
        )
        if terminal:
            weight = {observation["batches"][i]["id"]: cost["batches"][i] for i in terminal}
            for name in DETAIL:
                for record, length in zip(observation[name], cost[name], strict=True):
                    if record["batch_id"] in weight:
                        weight[record["batch_id"]] += length
            drop, freed = set(), 0
            for i in terminal:
                drop.add(observation["batches"][i]["id"])
                freed += weight[observation["batches"][i]["id"]]
                if freed >= excess:
                    break
            for name in ("batches", *DETAIL):
                key = "id" if name == "batches" else "batch_id"
                kept = [(r, c) for r, c in zip(observation[name], cost[name], strict=True) if r[key] not in drop]
                observation[name], cost[name] = [r for r, _ in kept], [c for _, c in kept]
        else:
            before = len(encode(observation["truncated"])) + len(encode(observation["coverage"]))
            observation["truncated"] = True
            observation["coverage"] = "partial"
            excess += len(encode(True)) + len(encode("partial")) - before
            # Trim 100 records at a time from whichever collection currently encodes largest.
            total = {k: (sum(cost[k]) + 1 if cost[k] else 2) for k in ("members", "inputs", *DETAIL[1:])}
            freed = 0
            while True:
                name = max((k for k in total if cost[k]), key=lambda k: total[k], default=None)
                if name is None:
                    raise ValueError("metadata exceeds public projection budget")
                keep = max(0, len(cost[name]) - 100)
                removed = sum(cost[name][keep:]) - (1 if keep == 0 else 0)
                observation[name], cost[name] = observation[name][:keep], cost[name][:keep]
                total[name] -= removed
                freed += removed
                if observation["collection_complete"][name]:
                    observation["collection_complete"][name] = False
                    freed -= 1  # `false` is one byte longer than `true`.
                if freed >= excess:
                    break
        size = len(encode(observation))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward the machine's publication credential to a redirect target.


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--clone", type=Path)
    parser.add_argument("--worker-root", type=Path, action="append", default=[])
    parser.add_argument("--public-repository", action="append", default=[])
    parser.add_argument("--status-url", default="http://127.0.0.1:8780/status/summary")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--publish-url")
    parser.add_argument("--token-file", type=Path)
    parser.add_argument("--state-file", type=Path, help="persistent publisher identity and single-process lock")
    parser.add_argument(
        "--recover-state",
        action="store_true",
        help="explicitly recover this queue's publisher identity from its authenticated receiver",
    )
    parser.add_argument("--interval", type=float, default=10)
    parser.add_argument("--follow", action="store_true")
    args = parser.parse_args(argv)
    if args.interval < 5 or args.interval > 300:
        parser.error("interval must be between 5 and 300 seconds")
    if args.publish_url and (not args.token_file or not args.state_file or not args.publish_url.startswith("https://")):
        parser.error("publication requires an HTTPS endpoint, --token-file and --state-file")
    from .runtime import running_revision

    revision = running_revision()
    print(f"queue monitoring: running revision {revision.sha} ({revision.source})", file=sys.stderr)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    facts = CommitFacts(args.clone)
    opener = urllib.request.build_opener(NoRedirect)
    if args.recover_state:
        if not args.publish_url or not args.state_file:
            parser.error("state recovery requires the publication endpoint and private state file")
        request = urllib.request.Request(
            args.publish_url.rstrip("/") + "/state",
            headers={
                "Authorization": "Bearer " + args.token_file.read_text().strip(),
                "User-Agent": "TauCetiQueue/recovery",
            },
        )
        with opener.open(request, timeout=10) as response:
            health = json.loads(response.read(65536))
        import uuid

        recovered = {"id": str(uuid.UUID(health["queue_source"])), "epoch": health["queue_fence"]["epoch"]}
        if type(recovered["epoch"]) is not int or not 0 < recovered["epoch"] < 2**53 - 2:
            parser.error("receiver returned an invalid source fence")
        args.state_file.parent.mkdir(parents=True, exist_ok=True)
        # A new recovery path is required; do not overwrite another process's
        # locked identity. Stop that sidecar explicitly before choosing recovery.
        fd = os.open(args.state_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(recovered, stream)
            stream.flush()
            os.fsync(stream.fileno())
    with ExitStack() as stack:
        identity = stack.enter_context(PublisherIdentity(args.state_file)) if args.state_file else None
        publisher = SnapshotPublisher(identity) if identity else None
        publication_health = None
        if publisher is not None:
            from .escalation import progress_notifier_from_environment

            try:
                notifier = progress_notifier_from_environment()
            except (OSError, ValueError) as error:
                print(f"queue monitoring: publication alerts go to the journal only ({error})", file=sys.stderr)
                notifier = None
            publication_health = PublicationHealth(
                args.state_file.with_name(args.state_file.stem + "-health.json"), notifier
            )
        return run(args, stop, facts, opener, publisher, publication_health)


def read_status(url, *, timeout=3):
    """The controller's status sections this projection reads; empty when the controller is unavailable.

    `/status/summary` omits the megabytes of task diagnostics and waiting inputs and never waits long
    for a reconciliation pass. A controller older than that route answers 404; read the full document.
    """
    try:
        try:
            with urllib.request.urlopen(url, timeout=timeout) as response:
                return json.loads(response.read(MAX_BYTES))
        except urllib.error.HTTPError as error:
            if error.code != 404 or not url.endswith("/status/summary"):
                raise
        with urllib.request.urlopen(url.removesuffix("/summary"), timeout=timeout) as response:
            return json.loads(response.read(MAX_BYTES))
    except (OSError, ValueError, http.client.HTTPException):
        return {}


# Publication without a committed snapshot for this long is an incident (decision log, 29 Nov 2026:
# the receiver rejected every snapshot for 42 hours and nobody was told).
PUBLICATION_ALERT_SECONDS = 30 * 60


class PublicationHealth:
    """The publisher's own record of its uploads, and one alert per publication outage.

    `path` keeps the last committed snapshot's time and the current streak of failed iterations
    (its start, length and last error), so a restart or a crash loop does not reset it. When no
    snapshot has committed for `threshold` seconds (counted from the last commit, or from the
    streak's start when none is recorded) an incident opens and one alert is sent through `notifier`
    (the queue's progress-alert Zulip configuration, `TAUCETI_QUEUE_PROGRESS_ALERT_ZULIP_CONFIG`);
    the next commit sends one recovery message. Without a notifier both go only to the journal.

    Messages are queued in the record before they are sent and leave it only once delivered, so a
    lost response is reconciled by its marker rather than repeated, and an undelivered recovery
    never blocks the next incident's alert. Delivery is retried at most every `retry` seconds, so a
    Zulip outage cannot slow publication down to its request timeouts.
    """

    def __init__(self, path, notifier, *, threshold=PUBLICATION_ALERT_SECONDS, retry=300, clock=time.time):
        self.path = Path(path)
        self.notifier = notifier
        self.threshold = threshold
        self.retry = retry
        self.clock = clock
        self.next_delivery = 0
        self.state = self._load()

    def _load(self):
        try:
            state = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}
        number = (int, float)
        valid = (
            isinstance(state, dict)
            and all(isinstance(state.get(k, 0), number) for k in ("last_commit_at", "failing_since", "incident"))
            and type(state.get("failures", 0)) is int
            and isinstance(state.get("last_error", ""), (str, type(None)))
            and isinstance(state.get("outbox", []), list)
            and all(
                isinstance(m, dict) and isinstance(m.get("marker"), str) and isinstance(m.get("content"), str)
                for m in state.get("outbox", [])
            )
        )
        return state if valid else {}

    def _save(self):
        # The record is advisory: losing a write must never stop publication.
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(encode(self.state))
            os.replace(temporary, self.path)
        except OSError as error:
            print(f"queue monitoring: publication record not saved ({type(error).__name__})", file=sys.stderr)

    def _queue(self, kind, incident, content):
        marker = f"tauceti-queue-publication-{kind}-{int(incident)}"
        content += f"\n\nAlert ID: {marker}"
        print("queue monitoring: " + content.replace("\n", " "), file=sys.stderr, flush=True)
        if self.notifier is not None:
            self.state.setdefault("outbox", []).append({"marker": marker, "content": content})
            self.next_delivery = 0

    def _deliver(self, now):
        outbox = self.state.get("outbox", [])
        if not outbox or now < self.next_delivery:
            return
        try:
            while outbox:
                self.notifier.send(outbox[0]["marker"], outbox[0]["content"], reconcile=True)
                outbox.pop(0)
        except Exception as error:  # noqa: BLE001 - a notifier fault must never stop publication
            self.next_delivery = now + self.retry
            print(f"queue monitoring: alert delivery failed ({type(error).__name__}); retrying", file=sys.stderr)
        if not outbox:
            self.state.pop("outbox", None)

    def record(self, succeeded, detail=None):
        """Account for one iteration; returns the record (for tests)."""
        now, state = self.clock(), self.state
        if succeeded:
            incident = state.pop("incident", None)
            if incident is not None:
                self._queue(
                    "recovered",
                    incident,
                    "**Tau Ceti merge queue: public queue publication recovered**\n\n"
                    f"A snapshot committed again after {round((now - incident) / 60)} min without one.",
                )
            for key in ("failing_since", "failures", "last_error"):
                state.pop(key, None)
            state["last_commit_at"] = now
        else:
            state.setdefault("failing_since", now)
            state["failures"] = state.get("failures", 0) + 1
            state["last_error"] = detail
            last = state.get("last_commit_at")
            since = state["failing_since"] if last is None else last
            if "incident" not in state and now - since >= self.threshold:
                state["incident"] = since
                text = (
                    "**Tau Ceti merge queue: public queue publication is failing**\n\n"
                    f"No snapshot has committed for {round((now - since) / 60)} min "
                    f"({state['failures']} failed attempts in a row; last error: {detail}). "
                    + (
                        f"The last commit was at {datetime.fromtimestamp(last, UTC):%Y-%m-%d %H:%M} UTC. "
                        if last
                        else ""
                    )
                    + "The public queue page is stale until this is fixed. "
                    "On the queue host: `journalctl --user -u tauceti-queue-monitoring`."
                )
                self._queue("failing", since, text)
        self._save()
        self._deliver(now)
        self._save()
        return state


def record_publication(health, succeeded, detail=None):
    """Account for one iteration in the advisory publication record; never fails publication."""
    if health is None:
        return
    try:
        health.record(succeeded, detail)
    except Exception as error:  # noqa: BLE001 - the record is advisory
        print(f"queue monitoring: publication record failed ({type(error).__name__})", file=sys.stderr)


def run(args, stop, facts, opener, publisher, health=None):
    task_observations = TaskObservations()
    retry_seconds = args.interval
    while not stop.is_set():
        iteration_started = time.monotonic()
        succeeded = False
        try:
            status = read_status(args.status_url)
            observation = project(
                args.database,
                status=status,
                worker_roots=args.worker_root,
                facts=facts,
                task_observations=task_observations,
                public_repositories=args.public_repository or ("TauCetiProject/TauCeti",),
            )
            payload = encode(observation)
            if args.output:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                temporary = args.output.with_suffix(".tmp")
                temporary.write_bytes(payload)
                os.replace(temporary, args.output)
            if args.publish_url:
                token = args.token_file.read_text().strip()

                def send(frame, token=token):
                    request = urllib.request.Request(
                        args.publish_url,
                        data=encode(frame),
                        method="POST",
                        headers={
                            "Authorization": "Bearer " + token,
                            "Content-Type": "application/json",
                            "User-Agent": "tauceti-queue-monitor/1",
                        },
                    )
                    try:
                        with opener.open(request, timeout=10) as response:
                            return json.loads(response.read(65536))
                    except urllib.error.HTTPError as error:
                        try:
                            result = json.loads(error.read(65536))
                        except (OSError, ValueError):
                            result = {}
                        code = result.get("code") if isinstance(result, dict) else None
                        if error.code == 409 and code == "resync":
                            raise ResyncRequired("receiver requires full state") from None
                        codes = {
                            401: "authentication",
                            403: "scope_mismatch",
                            429: "rate_limit",
                            503: "receiver_unavailable",
                        }
                        raise PublicationRejected(error.code, code or codes.get(error.code)) from None

                publisher.publish(observation, send)
                retry_seconds = args.interval
            elif not args.output:
                print(payload.decode(), flush=True)
            succeeded = True
        except (
            OSError,
            ValueError,
            sqlite3.Error,
            http.client.HTTPException,
            KeyError,
            TypeError,
            AttributeError,
        ) as error:
            # Exception text may contain private paths or request URLs. It is never telemetry.
            detail = str(error) if isinstance(error, PublicationRejected) else type(error).__name__
            print(f"queue monitoring: {detail}" + ("; retrying" if args.follow else ""), file=sys.stderr)
            retry_seconds = max(
                args.interval,
                300
                if isinstance(error, PublicationRejected) and 400 <= error.status < 500 and error.status != 429
                else min(60, retry_seconds * 2),
            )
            record_publication(health, False, detail)
            if not args.follow:
                return 1
        else:
            if args.publish_url:
                record_publication(health, True)
        # Successful upload time is part of the sampling interval. Slow work
        # may overrun freely; yield before another sample instead of catching up
        # in a hot loop. Failures retain their full post-request retry backoff.
        wait_seconds = max(1, args.interval - (time.monotonic() - iteration_started)) if succeeded else retry_seconds
        if not args.follow or stop.wait(wait_seconds):
            break
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
