"""Private receipts for prepared reports; resume publication before paying for prose."""

import contextlib
import errno
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from . import github_outbox as outbox
from . import github_transport as tr
from .constants import PROGRESS_REF, ROADMAP

MAX_ATTEMPTS = 6
MAX_WAIT_AGE = 7 * 86400

FILES = ("plan.json", "status-body.md", "section-body.md")
EMPTY_HISTORY_POLICY = hashlib.sha256(
    b'{"commits":{},"mappings":[],"schema":"tauceti-progress.migration/v1"}'
).hexdigest()


def history_policy_digest(plan):
    """Legacy plans used the empty policy; a changed policy is a changed input."""
    digest = plan.get("history_migration_sha256", EMPTY_HISTORY_POLICY)
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("invalid pinned history policy digest")
    return digest


def history_policy(plan_file, *, verify=False):
    """Locate Progress's canonical configuration snapshot beside its saved plan."""
    plan = json.loads(plan_file.read_text())
    if not isinstance(plan, dict):
        raise ValueError("invalid pinned history policy plan")
    if "history_migration_file" not in plan and "history_migration_sha256" not in plan:
        return None
    digest = history_policy_digest(plan)
    name = plan.get("history_migration_file")
    if digest == EMPTY_HISTORY_POLICY:
        return None  # the empty policy can be reconstructed without a file
    if name != f"plan.json.history-{digest}.json":
        raise ValueError("invalid pinned history policy sibling")
    policy = plan_file.parent / name
    if policy.is_symlink():
        raise ValueError("pinned history policy must not be a symlink")
    if verify:
        with policy.open("rb") as stream:
            raw = stream.read(16 * 1024 * 1024 + 1)
        if len(raw) > 16 * 1024 * 1024 or hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("pinned history policy hash mismatch")
    return policy


def facts_bundle(plan_file, *, verify=False):
    """Locate only the hash-named sibling emitted by Progress, never an arbitrary path.

    Publication receipts bind the plan and prose. Applying already prepared prose does not
    need this auxiliary input; losing it must not invalidate or regenerate paid output.
    """
    plan = json.loads(plan_file.read_text())
    pin = plan.get("documentation") if isinstance(plan, dict) else None
    if not isinstance(pin, dict) or (pin.get("mode") != "pages" and "bundle_file" not in pin):
        return None
    digest = pin.get("facts_sha256")
    name = pin.get("bundle_file")
    if (
        not isinstance(digest, str)
        or not re.fullmatch(r"[0-9a-f]{64}", digest)
        or name != f"plan.json.facts-{digest}.json.gz"
    ):
        raise ValueError("invalid pinned facts bundle sibling")
    bundle = plan_file.parent / name
    if bundle.is_symlink():
        raise ValueError("pinned facts bundle must not be a symlink")
    if verify and hashlib.sha256(bundle.read_bytes()).hexdigest() != digest:
        raise ValueError("pinned facts bundle hash mismatch")
    return bundle


def retain_facts_bundle(source, target):
    """Keep immutable history without duplicating its bytes on the same filesystem."""
    with tempfile.TemporaryDirectory(prefix=".facts-", dir=target.parent) as tmp:
        candidate = Path(tmp) / "bundle"
        try:
            os.link(source, candidate)
        except OSError as exc:
            if exc.errno not in (errno.EXDEV, errno.EPERM, errno.EMLINK, errno.EOPNOTSUPP, errno.ENOSYS):
                raise
            shutil.copyfile(source, candidate)
        with candidate.open("rb") as retained:
            os.fsync(retained.fileno())
        os.replace(candidate, target)
        directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def fingerprints(work):
    values = {}
    for name in FILES:
        body = (work / name).read_bytes()
        if not body.strip():
            raise ValueError("empty prepared report")
        values[name] = hashlib.sha256(body).hexdigest()
    plan = json.loads((work / "plan.json").read_text())
    if not isinstance(plan, dict) or not all(
        plan.get(k) for k in ("roadmap", "from_sha", "to_sha", "status_path", "progress_path")
    ):
        raise ValueError("incomplete prepared plan")
    return values


def retained(cfg):
    """Local-only discovery, including pre-receipt reports tied to a retained fork intent."""
    work = cfg.state / "progress/work"
    receipt = work / "publication.json"
    try:
        hashes = fingerprints(work)
        if receipt.exists():
            value = json.loads(receipt.read_text())
            if (
                isinstance(value, dict)
                and isinstance(value.get("actor"), str)
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", value["actor"])
                and isinstance(value.get("retry_at", 0), (int, float))
                and isinstance(value.get("started", 0), (int, float))
                and isinstance(value.get("waits", 0), int)
                and value.get("waits", 0) >= 0
                and isinstance(value.get("attempts", 0), int)
                and value.get("attempts", 0) >= 0
                and (value.get("version") is None or isinstance(value["version"], str))
                and value.get("files") == hashes
            ):
                return value
            return None
        done = work / "publication-done.json"
        if done.exists() and json.loads(done.read_text()).get("files") == hashes:
            return None
        if (work / "writing.json").exists():
            return None  # fresh-writer attempts never acquire legacy publication authority
        # Old versions wrote prose then failed creating the fork. Do not adopt
        # arbitrary leftover model files without the matching publication evidence.
        env = dict(os.environ)
        paths = outbox.intent_paths(env)
        paths |= outbox.intent_paths(env, suffix="complete")
        plan = json.loads((work / "plan.json").read_text())
        for path in paths:
            try:
                value = json.loads(path.read_text())
                if (outbox.fork_upstream(value["argv"]) or "").lower() != ROADMAP.lower():
                    continue
                who = value.get("context", {}).get("actor") or env.get("TAUCETI_GITHUB_ACCOUNT")
                if who and legacy_branch_matches(cfg, plan):
                    return {
                        "actor": who.lower(),
                        "files": hashes,
                        "legacy": True,
                        "retry_at": 0,
                        "version": PROGRESS_REF,
                        "attempts": 0,
                        "fork_intent": str(path),
                    }
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue

    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def begin_writing(cfg):
    """Fence legacy adoption before changing any canonical inputs or output bodies."""
    tr.atomic(cfg.state / "progress/work/writing.json", {"version": 1})


def legacy_branch_matches(cfg, plan):
    """The old proxy recorded Worker cwd, not the roadmap cwd. Bind the saved
    window to its actual local report commit instead of guessing from cwd/mtime.
    """
    try:
        branch = f"progress/{plan['from_sha'][:7]}-{plan['to_sha'][:7]}/{plan['roadmap']}"
        result = subprocess.run(
            ["git", "-C", str(cfg.state / "progress/roadmap"), "show", f"{branch}:{plan['progress_path']}"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode:
            return False
        headers = re.findall(r"<!--\s*tauceti-progress:v1\s*(\{.*?\})\s*-->", result.stdout, re.S)
        header = json.loads(headers[-1])
        return all(header.get(k) == plan.get(k) for k in ("roadmap", "from_sha", "to_sha")) and header["prs"] == sorted(
            set(plan["prs"])
        )
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, IndexError):
        return False


def park(cfg, value, reason):
    """Keep a private recovery bundle before allowing a new report to be planned."""
    work = cfg.state / "progress/work"
    parent = cfg.state / "progress/retained"
    saved = parent / uuid.uuid4().hex
    try:
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(prefix=".pending-", dir=parent) as tmp:
            staged = Path(tmp)
            # Not facts.json's tree index: 200 MB that `facts` rebuilds from the pinned documentation.
            names = [*FILES, "facts.json", "progress-prompt.md"]
            for locate in (facts_bundle, history_policy):
                try:
                    if bundle := locate(work / "plan.json"):
                        names.append(bundle.name)
                except (OSError, ValueError):
                    pass  # retain core publication artifacts even when auxiliary metadata is damaged
            for name in names:
                source = work / name
                if source.is_file():
                    if name.startswith(("plan.json.facts-", "plan.json.history-")):
                        retain_facts_bundle(source, staged / name)
                        continue
                    with open(staged / name, "wb", opener=lambda p, f: os.open(p, f, 0o600)) as target:
                        target.write(source.read_bytes())
                        target.flush()
                        os.fsync(target.fileno())
            record = {**value, "status": "parked", "reason": reason, "saved": str(saved)}
            tr.atomic(staged / "publication.json", record)
            directory = os.open(staged, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            os.replace(staged, saved)
            directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    except OSError as exc:
        from .config import ProgressPreparationUnavailable

        retry_at = time.time() + 300
        # A large bundle copy can fail while a small receipt update still succeeds. Keep the
        # publication authority and defer ordinary selection instead of retrying every loop.
        with contextlib.suppress(OSError):
            tr.atomic(work / "publication.json", {**value, "retry_at": retry_at})
        raise ProgressPreparationUnavailable(
            f"waiting-progress-storage: could not retain prepared report: {exc}", retry_at=retry_at
        ) from exc
    complete(cfg, record)
    return saved


def parked_window(cfg, plan):
    """Never pay to regenerate the exact window already saved for inspection."""
    for path in (cfg.state / "progress/retained").glob("*/plan.json"):
        try:
            if path.parent.name.startswith("."):
                continue
            receipt = json.loads((path.parent / "publication.json").read_text())
            if receipt.get("status") != "parked":
                continue
            previous = json.loads(path.read_text())
            # A policy change cannot authorize paying again for a parked window. This is
            # a paid-work fence, not permission to reuse the old plan or its facts.
            if all(previous.get(key) == plan.get(key) for key in ("roadmap", "from_sha", "to_sha", "prs")):
                return path.parent
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return None


def save(cfg, actor, version, *, place=False):
    """The receipt for freshly written bodies. `place`: the report has lost its place under
    progress_max_open and is published only once a new count finds it one."""
    work = cfg.state / "progress/work"
    value = {"actor": actor.lower(), "files": fingerprints(work), "version": version, "retry_at": 0}
    if place:
        value["place"] = True
    tr.atomic(work / "publication.json", value)
    return value


def wait_for_place(cfg, value, delay):
    """No place under progress_max_open yet: look again in `delay` seconds, charging nothing."""
    value = {**value, "place": True, "retry_at": time.time() + delay}
    tr.atomic(cfg.state / "progress/work/publication.json", value)
    return value


def defer(cfg, value):
    """Charge an attempt at publication, which is made with a place, whatever `save` said."""
    value = {k: v for k, v in value.items() if k != "place"}
    value = {
        **value,
        "started": value.get("started") or time.time(),
        "version": value.get("version") or PROGRESS_REF,
        "attempts": value.get("attempts", 0) + 1,
        "retry_at": time.time() + 300,
    }
    tr.atomic(cfg.state / "progress/work/publication.json", value)
    return value


def temporary_wait(cfg, value):
    """Infrastructure waits never spend a report attempt or paid error budget."""
    waits = value.get("waits", 0) + 1
    delay = (300, 900, 3600, 14400)[min(waits - 1, 3)]
    value = {
        **value,
        "attempts": max(0, value.get("attempts", 1) - 1),
        "waits": waits,
        "started": value.get("started") or time.time(),
        "retry_at": time.time() + delay,
    }
    if time.time() - value["started"] >= MAX_WAIT_AGE:
        return park(cfg, value, "publication unavailable for seven days; artifacts retained for recovery")
    tr.atomic(cfg.state / "progress/work/publication.json", value)
    return None


def complete(cfg, value):
    work = cfg.state / "progress/work"
    tr.atomic(work / "publication-done.json", {**value, "completed": time.time()})
    (work / "publication.json").unlink(missing_ok=True)
