"""One shallow Git fetch per host/TTL and immutable, read-only per-commit checkouts.

No GitHub REST calls are needed to list roadmap directories. Writable progress clones stay separate.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

from . import github_transport as transport

_HOLDERS = {}
# How long a superseded snapshot nobody holds a lease on is kept. Readers and attached
# destinations hold file-lock leases, so the age only bounds how fast copies pile up: a review
# worker refreshes the roadmap every five minutes (`agents.review_roadmap`) and each new
# commit is a full checkout, which at a day's retention is hundreds of trees per host.
UNLEASED_SNAPSHOT_AGE = 3600


def root() -> Path:
    return Path(os.environ.get("TAUCETI_SHARED_REPOSITORIES_DIR", transport.root() / "repositories"))


def review_mathlib_cache() -> str:
    """Opaque Review-owned source store; an explicit empty override disables it."""
    return os.environ.get("TAUCETI_REVIEW_MATHLIB_CACHE", str(root().absolute() / "review-mathlib"))


def _git(*args) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *map(str, args)], capture_output=True, text=True, timeout=120)


def _fetch(mirror: Path, ref: str) -> subprocess.CompletedProcess:
    try:
        return _git("--git-dir", mirror, "fetch", "--depth=1", "origin", ref)
    except (OSError, subprocess.SubprocessError):
        return subprocess.CompletedProcess([], 1)


def _absent(mirror: Path, branch: str) -> bool:
    """True only when the remote answers and lists no `branch`; any failure to ask is False."""
    try:
        return _git("--git-dir", mirror, "ls-remote", "--exit-code", "origin", "refs/heads/" + branch).returncode == 2
    except (OSError, subprocess.SubprocessError):
        return False


# Each lists-branch snapshot this process was handed, by its resolved path: the branch, and "branch"
# (taken from it), "default" (the remote has no such branch) or "unavailable" (see lists_unavailable).
_SOURCES: dict[str, tuple[str, str]] = {}


def lists_unavailable(path: Path) -> str | None:
    """Why the roadmap checkout at `path`, attached by this process, is not one a goal may assign
    from; None when it is, or when no lists branch is selected. A checkout is refused when it is
    the default branch served because the selected branch could not be fetched and no snapshot of
    it was kept, or when this process did not attach it."""
    from .config import roadmap_lists_ref

    branch = roadmap_lists_ref()
    if branch is None:
        return None
    taken, source = _SOURCES.get(str(Path(path).resolve()), ("", ""))
    if taken != branch:
        source = ""
    if source in ("branch", "default"):
        return None
    if source == "unavailable":
        return f"the roadmap branch {branch} could not be fetched and no earlier snapshot of it is kept"
    return f"the roadmap checkout was not taken from the branch {branch}"


@contextlib.contextmanager
def borrowed_snapshot(repo, *, ttl=3600):
    """Hold a snapshot only while the caller reads it; process exit also releases it."""
    leases = []
    try:
        yield snapshot(repo, ttl=ttl, _leases=leases)
    finally:
        for lease in leases:
            lease.close()


def _version_lock(base, version):
    directory = base / "locks-v3"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return (directory / (version + ".lock")).open("a+")


def snapshot(repo: str, *, ttl: int = 3600, _leases=None) -> Path | None:
    """Return a process-lifetime path; bounded readers use borrowed_snapshot. The roadmap repository
    is read from config.roadmap_lists_ref() when one is set, else from its default branch."""
    from . import constants
    from .config import log, roadmap_lists_ref

    branch = roadmap_lists_ref() if repo == constants.ROADMAP else None
    # Each branch has its own mirror, state and snapshots, so a change of setting never serves the
    # other branch's tree and workers with different settings do not refetch over each other.
    key = hashlib.sha256((repo if branch is None else repo + "\0" + branch).encode()).hexdigest()
    base = root() / key
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    with transport.locked(base / "fetch.lock", timeout=120):
        import json

        try:
            state = json.loads((base / "state.json").read_text())
        except (OSError, ValueError):
            state = {}
        mirror = base / "mirror.git"
        if not mirror.exists():
            temp = base / ("mirror-" + uuid.uuid4().hex)
            result = _git("clone", "--bare", "--depth=1", "--", "https://github.com/" + repo, temp)
            if result.returncode:
                shutil.rmtree(temp, ignore_errors=True)
                return None
            temp.rename(mirror)
            _git("--git-dir", mirror, "config", "remote.origin.pushurl", "no_push")
        stale = branch is not None and state.get("source") not in ("branch", "default", "unavailable")
        if not state.get("sha") or stale or time.time() - state.get("fetched", 0) >= ttl:
            fetched = _fetch(mirror, "HEAD" if branch is None else "refs/heads/" + branch)
            source, kept = state.get("source"), False
            if branch is not None and not fetched.returncode:
                source = "branch"
            elif branch is not None and _absent(mirror, branch):
                fetched, source = _fetch(mirror, "HEAD"), "default"
                if state.get("condition") != "absent":
                    log(f"{repo}: the remote has no branch {branch}; reading the default branch")
            elif branch is not None and state.get("sha") and source in ("branch", "default"):
                # A failed refresh keeps the last snapshot rather than mixing in the default branch,
                # whose generated lists can trail its READMEs.
                kept = True
                if state.get("condition") != "kept":
                    log(f"{repo}: branch {branch} could not be fetched; keeping the snapshot at {state['sha'][:12]}")
            elif branch is not None:
                # Readers other than goal rounds still get a tree; lists_unavailable refuses it to them.
                fetched, source = _fetch(mirror, "HEAD"), "unavailable"
                if state.get("condition") != "unavailable":
                    log(
                        f"{repo}: branch {branch} could not be fetched and no snapshot of it is kept; reading the "
                        "default branch, from which no goal item is assigned"
                    )
            sha = state.get("sha") if source == state.get("source") else None
            if not kept and (not fetched.returncode or not sha):
                rev = _git("--git-dir", mirror, "rev-parse", "FETCH_HEAD" if not fetched.returncode else "HEAD")
                if rev.returncode:
                    return None
                sha = rev.stdout.strip()
            if len(sha) != 40 or any(c not in "0123456789abcdef" for c in sha):
                return None
            refreshed = fetched.returncode == 0 and not kept and source != "unavailable"
            state = {**state, "sha": sha, "fetched": time.time() if refreshed else 0}
            if branch is not None:
                condition = "kept" if kept else {"branch": "fetched", "default": "absent"}.get(source, source)
                state.update(source=source, condition=condition)
            transport.atomic(base / "state.json", state)
        # A linked worktree's .git points outside the mounted tree and breaks inside Bubble.
        # Use a self-contained shallow Git copy; all workers still share one immutable version.
        # Old deployed collectors only enumerate snapshots-v2 and PID JSON leases.
        # Keep file-lock lifetimes separate during live upgrades. Lock inodes stay
        # outside snapshots and are never removed while callers can open them.
        target = base / "snapshots-v3" / state["sha"]
        if target.exists() and state.get("snapshot_v3_ready") != state["sha"]:
            # Validate trees published by older clients which cloned in place.
            head = _git("-C", target, "rev-parse", "HEAD")
            clean = _git("-C", target, "diff", "--quiet", "HEAD", "--")
            if head.returncode or head.stdout.strip() != state["sha"] or clean.returncode:
                for directory, _, _ in os.walk(target):
                    Path(directory).chmod(0o700)
                shutil.rmtree(target)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            _git("--git-dir", mirror, "update-ref", "refs/heads/snapshot", state["sha"])
            staging = target.with_name(".staging-" + uuid.uuid4().hex)
            try:
                result = _git("clone", "--no-local", "--depth=1", "--branch=snapshot", "--", mirror, staging)
                if result.returncode:
                    return None
                _git("-C", staging, "config", "remote.origin.url", "https://github.com/" + repo)
                _git("-C", staging, "config", "remote.origin.pushurl", "no_push")
                staging.rename(target)
            finally:
                if staging.exists():
                    shutil.rmtree(staging, ignore_errors=True)
            for directory, _, files in os.walk(target, topdown=False):
                for name in files:
                    item = Path(directory) / name
                    if not item.is_symlink():
                        item.chmod(0o555 if item.stat().st_mode & 0o111 else 0o444)
                Path(directory).chmod(0o555)
        if state.get("snapshot_v3_ready") != state["sha"]:
            state["snapshot_v3_ready"] = state["sha"]
            transport.atomic(base / "state.json", state)
        reader = _version_lock(base, state["sha"])
        try:
            # Acquisition and collection are serialized by fetch.lock, so this
            # cannot wait on a cooperating collector or publisher.
            fcntl.flock(reader, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BaseException:
            reader.close()
            raise
        if branch is not None:
            _SOURCES[str(target.resolve())] = (branch, state["source"])
        if _leases is not None:
            _leases.append(reader)
        else:
            held = _HOLDERS.setdefault(("snapshot", str(target)), reader)
            if held is not reader:
                reader.close()
        try:
            for old in target.parent.iterdir():
                if old.name == state["sha"] or time.time() - old.stat().st_mtime <= UNLEASED_SNAPSHOT_AGE:
                    continue
                with _version_lock(base, old.name) as lease:
                    try:
                        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue
                    for directory, _, _ in os.walk(old):
                        Path(directory).chmod(0o700)
                    shutil.rmtree(old)
                    Path(lease.name).unlink(missing_ok=True)
        except OSError as error:
            from .config import log

            log(f"shared repository housekeeping deferred: {error}")
        return target


def attach(repo: str, destination: Path, *, ttl: int) -> bool:
    leases = []
    link = None
    try:
        target = snapshot(repo, ttl=ttl, _leases=leases)
        if target is None:
            return False
        destination.parent.mkdir(parents=True, exist_ok=True)
        link = destination.with_name(destination.name + "." + uuid.uuid4().hex)
        link.symlink_to(target, target_is_directory=True)
        if destination.is_dir() and not destination.is_symlink():
            shutil.rmtree(destination)
        link.replace(destination)
        # Retarget only at the destination owner's existing preparation boundary.
        # A failed attach leaves the previous destination's lease intact.
        previous = _HOLDERS.get(("attach", str(destination.absolute())))
        _HOLDERS[("attach", str(destination.absolute()))] = leases.pop()
        if previous is not None:
            previous.close()
        return True
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        for lease in leases:
            lease.close()
        if link is not None:
            link.unlink(missing_ok=True)
