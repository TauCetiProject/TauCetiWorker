"""Shared read caching and allow-listed GitHub HTTP accounting, including gh subprocesses.

No tokens, query strings, request/response bodies or raw debug traces enter accounting.
Cache entries are credential-scoped; fresh checks bypass them, and writes invalidate them.
"""

from __future__ import annotations

import argparse
import contextlib
import contextvars
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

_fresh = contextvars.ContextVar("github_fresh", default=False)
_direct = contextvars.ContextVar("github_direct", default=False)
_advisory = contextvars.ContextVar("source_advisory", default=False)
_retry_reads = contextvars.ContextVar("github_retry_reads", default=True)
_revision = contextvars.ContextVar("github_revision", default="")
_cache_hit = contextvars.ContextVar("github_cache_hit", default=False)
_cache_only = contextvars.ContextVar("source_cache_only", default=False)
_state_fallback = contextvars.ContextVar("github_state_fallback", default=False)
_pacing_latched = contextvars.ContextVar("github_fallback_pacing_latched", default=False)
_request_context = contextvars.ContextVar("github_request_context", default=None)


def root() -> Path:
    return Path(
        os.environ.get(
            "TAUCETI_GITHUB_SHARED_DIR",
            Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "tauceti/github-shared",
        )
    )


def scope(env=None) -> str | None:
    env = os.environ if env is None else env
    token = env.get("GH_TOKEN") or env.get("GITHUB_TOKEN")
    # A login is not a permission boundary: two tokens of one account can see different repos.
    if not token:
        return None
    return hashlib.sha256((env.get("GH_HOST", "github.com") + "\0" + token).encode()).hexdigest()


def quota_scope(identity):
    if not identity:
        return None
    try:
        return json.loads((root() / "identities" / (identity + ".json")).read_text())["quota_scope"]
    except (OSError, ValueError, KeyError):
        return identity


def register_principal(user_id: int, login: str, env=None):
    """User primary quotas are shared by tokens; cache permissions remain credential-scoped."""
    identity = scope(env)
    if not identity:
        return
    primary = hashlib.sha256(("github.com:user:" + str(user_id)).encode()).hexdigest()
    try:
        atomic(root() / "identities" / (identity + ".json"), {"quota_scope": primary, "principal": login})
    except OSError:
        return  # Verified authentication does not depend on the optional local cache.
    for path in (root() / "quota" / identity).glob("*.json"):
        try:
            record = json.loads(path.read_text())
            if path.stem != "secondary":
                remember_quota({**record, "resource": path.stem}, primary)
        except (OSError, ValueError):
            continue


class CacheOnlyMiss(Exception):
    """A cache-only read found no current observation; nothing was fetched."""


@contextlib.contextmanager
def read_context(
    *,
    fresh: bool = False,
    revision: str = "",
    direct: bool = False,
    retry: bool = True,
    advisory: bool | None = None,
    cache_only: bool = False,
):
    a = _fresh.set(_fresh.get() or fresh)
    b = _revision.set(revision or _revision.get())
    c = _cache_hit.set(False)
    d = _direct.set(_direct.get() or direct)
    e = _retry_reads.set(_retry_reads.get() and retry)
    f = _advisory.set(_advisory.get() if advisory is None else advisory)
    g = _cache_only.set(_cache_only.get() or cache_only)
    try:
        yield
    finally:
        _fresh.reset(a)
        _revision.reset(b)
        _cache_hit.reset(c)
        _direct.reset(d)
        _retry_reads.reset(e)
        _advisory.reset(f)
        _cache_only.reset(g)


@contextlib.contextmanager
def state_fallback(active: bool = True):
    """Mark the direct reads that stand in for a GitHub state service read that just failed.

    Only these are paced while the service is failing (see FALLBACK_WINDOW): every other read on
    the host, fresh and direct checks included, never asked the service and is not throttled by
    its outage."""
    token = _state_fallback.set(_state_fallback.get() or active)
    try:
        yield
    finally:
        _state_fallback.reset(token)


@contextlib.contextmanager
def latched_pacing():
    """Keep pacing a read that was already refused for pacing when it is asked again: readers
    waiting out the pacer stop asking the service, so the fallback marker expiring meanwhile is not
    evidence that it recovered."""
    token = _pacing_latched.set(True)
    try:
        yield
    finally:
        _pacing_latched.reset(token)


def clear_block(resource, since):
    """Forget this worker's `resource` block recorded at or after `since` (its read then succeeded),
    so a later unrelated failure is not taken for a GitHub pause."""
    identity = quota_scope(scope()) or FALLBACK_UNSCOPED
    worker = hashlib.sha256(os.environ.get("TAUCETI_WORKER_ID", "unknown").encode()).hexdigest()
    path = root() / "blocked" / identity / (worker + ".json")
    try:
        record = json.loads(path.read_text())
        if record.get("resource") == resource and record.get("time", 0) >= since:
            path.unlink()
    except (OSError, ValueError, AttributeError, TypeError):
        pass


def state_fallback_reads():
    """Whether reads in this context replace a failed state service read (and a direct context
    never asked the service)."""
    return _state_fallback.get() and not _direct.get()


def cache_only():
    """Answer source reads only from current cached observations, raising CacheOnlyMiss otherwise."""
    return _cache_only.get()


def advisory_reads():
    return _advisory.get()


def direct_reads():
    return _direct.get()


def retry_reads():
    return _retry_reads.get()


def cache_hit():
    return _cache_hit.get()


def read_policy():
    """Freshness and revision for direct source adapters sharing this read context."""
    return _fresh.get(), _revision.get()


def note_cache_hit():
    """Mark a reused local observation so review-state cannot call it fresh."""
    _cache_hit.set(True)


class LockWaitExpired(OSError):
    """Another process held a shared lock for the whole wait."""


@contextlib.contextmanager
def locked(path: Path, *, timeout: float = 30):
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(path, "a", opener=lambda name, flags: os.open(name, flags, 0o600)) as f:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LockWaitExpired("shared GitHub lock wait expired") from None
                time.sleep(0.05)
        yield


def atomic(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with open(tmp, "w", opener=lambda name, flags: os.open(name, flags, 0o600)) as f:
            json.dump(value, f)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _generation_file(scope):
    return root() / "generations" / hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()


def generation(key=None) -> str:
    if key and key[0] == "permissions":
        paths = [_generation_file(["permissions", scope(), key[1]])]
    else:
        paths = [root() / "generation"]
        if key and len(key) > 1 and isinstance(key[1], str) and "/" in key[1]:
            repo = key[1].lower()
            paths.append(_generation_file([repo]))
            if key[0] in ("issue_comments", "review_comments", "progress", "review_state"):
                paths.append(_generation_file([repo, "comments"]))
            paths.append(
                _generation_file(
                    [
                        repo,
                        str(key[2])
                        if key[0] != "open_prs" and len(key) > 2 and isinstance(key[2], int)
                        else "inventory",
                    ]
                )
            )
    values = []
    for path in paths:
        try:
            values.append(path.read_text())
        except OSError:
            values.append("")
    return json.dumps(values)


def invalidate_permissions(repo, env=None):
    try:
        atomic(_generation_file(["permissions", scope(env), repo]), uuid.uuid4().hex)
    except OSError:
        pass


def shared_generation(scope):
    """An explicitly scoped cache generation, independent of unrelated writes."""
    try:
        return _generation_file(scope).read_text()
    except OSError:
        return ""


def invalidate_shared(scope):
    try:
        atomic(_generation_file(scope), uuid.uuid4().hex)
    except OSError:
        pass


def invalidate(args=None):
    """Invalidate mutable reads affected by a write, without expiring permissions or immutable data."""
    try:
        endpoint = api_endpoint(args or []) or ""
        match = re.match(r"repos/([^/]+/[^/]+)/(issues|pulls)/(\d+)(/.*)?$", endpoint.split("?")[0])
        comment = re.fullmatch(
            r"repos/([^/]+/[^/]+)/(?:issues|pulls)/comments/\d+(?:/reactions)?", endpoint.split("?")[0]
        )
        repo = None
        if comment:
            scopes = [[comment[1].lower(), "comments"]]
        elif match:
            repo, _, number, suffix = match.groups()
            scopes = [[repo.lower(), number]]
            if not suffix or suffix.startswith(("/labels", "/assignees", "/requested_reviewers")):
                scopes.append([repo.lower(), "inventory"])
        else:
            repository = re.match(r"repos/([^/]+/[^/]+)/", endpoint)
            if repository:
                repo = repository[1]
            elif args:
                repo = next((args[i + 1] for i, a in enumerate(args[:-1]) if a in ("--repo", "-R")), None)
            if repo and len(args) > 2 and args[:1] in (["pr"], ["issue"]) and args[2].isdigit():
                scopes = [[repo.lower(), args[2]]]
                if args[1] in ("close", "reopen", "merge", "ready", "edit"):
                    scopes.append([repo.lower(), "inventory"])
            else:
                scopes = [[repo.lower()]] if repo else []
        if scopes:
            for value in scopes:
                atomic(_generation_file(value), uuid.uuid4().hex)
        else:
            atomic(root() / "generation", uuid.uuid4().hex)
    except OSError:
        pass


def event(value: dict):
    try:
        record = {
            "time": time.time(),
            "worker": os.environ.get("TAUCETI_WORKER_ID", "unknown"),
            "phase": os.environ.get("TAUCETI_GITHUB_PHASE", "survey"),
            **(_request_context.get() or {}),
            **value,
        }
        with locked(root() / "accounting.lock", timeout=0.05):
            path = root() / "requests.jsonl"
            # Keep bounded evidence on long-running hosts; reports cover retained records only.
            if path.exists() and path.stat().st_size > 64 * 1024 * 1024:
                path.replace(root() / "requests.previous.jsonl")
            with open(path, "a", opener=lambda name, flags: os.open(name, flags, 0o600)) as f:
                f.write(json.dumps(record) + "\n")
    except OSError:
        pass


def prune_shared_cache():
    """Cap persisted read data, with one inexpensive cleanup per five minutes."""
    from tauceti_worker.read_cache import prune_read_cache

    cache = root() / "cache"
    marker = cache / ".pruned.json"

    def recent():
        try:
            return 0 <= time.time() - marker.stat().st_mtime < 300
        except OSError:
            return False

    if recent():
        return
    try:
        with locked(cache / ".prune.lock", timeout=0.05):
            if recent():
                return
            # Above the live set: two review observations per open PR plus listings and other reads.
            prune_read_cache(cache, max_files=8192, max_bytes=256 * 1024 * 1024)
            atomic(marker, {"time": time.time()})
    except OSError:
        pass  # Cache cleanup never gates a source read.


def _shared_path(key, identity):
    digest = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()
    return root() / "cache" / identity / (digest + ".json")


def update_shared(key, mutate, *, identity, generation_scope, lock_timeout: float = 5) -> bool:
    """Replace one current cached value in place, keeping its age and revision.

    The lock excludes an in-flight leader, whose result could predate the correction. False means
    nothing current was updated (no entry, another generation, a held lock or storage failure); the
    caller then decides whether to invalidate instead.
    """
    path = _shared_path(key, identity)
    try:
        with locked(path.with_suffix(".lock"), timeout=lock_timeout):
            cached = json.loads(path.read_text())
            if cached["generation"] != shared_generation(generation_scope):
                return False
            atomic(path, {**cached, "value": mutate(cached["value"])})
            return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def stored_shared(key, *, identity):
    """The value last stored under `key`, whatever its age or generation, as the base of an
    incremental refresh, never as an answer. None when there is none or this context bypasses
    the shared cache."""
    if not identity or _fresh.get() or os.environ.get("TAUCETI_GITHUB_CACHE_BYPASS") == "1":
        return None
    try:
        cached = json.loads(_shared_path(key, identity).read_text())
        return cached["value"] if cached.get("revision", "") == _revision.get() else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


# How recently a leader must have started for its still-pending attempt to count as a failure
# when the next caller takes the lock (see shared_read). Older pending attempts are forgotten.
DEAD_LEADER_WINDOW = 3600


def shared_read(
    key,
    fetch,
    *,
    ttl: float = 30,
    identity=None,
    immutable: bool = False,
    lock_timeout: float = 30,
    generation_scope=None,
    coalesce_failures: bool = False,
    keep_base: bool = False,
    failure_backoff: float = 0,
    failure_jitter: float = 0,
    stale_for: float = 0,
    fallback: dict | None = None,
):
    """Coalesce a complete logical read under a per-key lock. Never cache failures.

    Network/parser exceptions propagate; unavailable storage merely disables caching. Generation
    checks prevent an overlapping write from publishing a pre-write result after invalidation.
    Explicit generation scopes use invalidate_shared rather than unrelated GitHub writes.
    Opt-in completion markers share unavailable reads only with existing waiters, and a waiter
    whose lock wait expires behind a running leader is unavailable rather than a second fetch.
    With `keep_base`, a value that a write invalidated while it was fetched is still stored, under
    the generation it began in, so it never answers a read but stays a base for stored_shared.
    The default invokes each caller's fetch after failures, preserving fetch side effects.

    With `failure_backoff`, a leader whose fetch returns None records that under the key's lock,
    and for that many seconds, lengthened by a random fraction of up to `failure_jitter` of it so
    hosts do not retry in step, no caller elects a new leader; a stored current result clears the
    record. A leader that died while fetching (its attempt still pending when the next caller takes
    the lock, within DEAD_LEADER_WINDOW) counts as a failure too: callers that time out, or a
    process killed mid-listing, would otherwise start the next listing at once. With `stale_for`,
    a caller that gets no answer (a failed fetch, a coalesced failure, the backoff or an expired
    wait) is answered instead by the stored value if it is at most that many seconds old and still
    of the current generation and revision; `fallback` then receives its `age`. A read that
    bypasses the shared cache never backs off or reads a stale value.
    """
    identity = identity or scope()
    bypass = not identity or _fresh.get() or os.environ.get("TAUCETI_GITHUB_CACHE_BYPASS") == "1"
    if bypass and _cache_only.get():
        raise CacheOnlyMiss("shared cache bypassed")
    if bypass:
        return fetch()
    requested_at = time.time()
    path = _shared_path(key, identity)
    attempt = path.with_suffix(".attempt")
    unavailable_marker = _shared_path([*key, "unavailable"], identity)

    def current_generation():
        return generation(key) if generation_scope is None else shared_generation(generation_scope)

    def backing_off():
        if not failure_backoff:
            return False
        try:
            marker = json.loads(unavailable_marker.read_text())
            # The failing leader chose this backoff's length; older runtimes record none.
            length = marker.get("for", failure_backoff)
            if isinstance(length, bool) or not isinstance(length, (int, float)):
                length = failure_backoff
            length = min(max(length, failure_backoff), failure_backoff * (1 + failure_jitter))
            return marker.get("revision", "") == _revision.get() and 0 <= time.time() - marker["time"] < length
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return False

    def record_failure():
        with contextlib.suppress(OSError):
            atomic(
                unavailable_marker,
                {
                    "time": time.time(),
                    "revision": _revision.get(),
                    "for": failure_backoff * (1 + random.uniform(0, failure_jitter)),
                },
            )

    def published_since(started, cached):
        """Whether a value or a failure was recorded after an attempt that began at `started`."""
        for record in (cached, None):
            try:
                if record is None:
                    record = json.loads(unavailable_marker.read_text())
                if record["time"] >= started:
                    return True
            except (OSError, ValueError, KeyError, TypeError):
                pass
        return False

    def last_good(cached):
        """The stored value as a bounded-age answer when no current one is available, else None."""
        if not stale_for:
            return None
        try:
            age = time.time() - cached["time"]
            if (
                cached["generation"] == current_generation()
                and cached.get("revision", "") == _revision.get()
                and 0 <= age <= stale_for
            ):
                if fallback is not None:
                    fallback["age"] = age
                _cache_hit.set(True)
                return cached["value"]
        except (KeyError, TypeError):
            pass
        return None

    def stored():
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return None

    if _cache_only.get():
        # Atomic replacement makes an unlocked read safe; waiting on a leader would be a fetch.
        try:
            cached = json.loads(path.read_text())
            if (
                (immutable or cached["generation"] == current_generation())
                and cached.get("revision", "") == _revision.get()
                and 0 <= time.time() - cached["time"] < ttl
            ):
                _cache_hit.set(True)
                return cached["value"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        raise CacheOnlyMiss("no current shared observation")

    def finished(outcome):
        if not coalesce_failures:
            return
        with contextlib.suppress(OSError):
            atomic(attempt, {"finished_at": time.time(), "revision": _revision.get(), "outcome": outcome})

    try:
        # A caller under a network deadline (the review-index refresher, which holds the host's
        # refresh lock) waits for this one no longer than its time left. This module also runs as
        # the standalone `gh` proxy script, where net_connect is not loaded and no deadline is set.
        net_connect = sys.modules.get("tauceti_worker.net_connect")
        left = None if net_connect is None else net_connect.remaining()
        cm = locked(
            path.with_suffix(".lock"), timeout=lock_timeout if left is None else max(0.0, min(lock_timeout, left))
        )
        cm.__enter__()
    except LockWaitExpired:
        if coalesce_failures:
            # The leader is still fetching. A second fetch would only compete with it (every
            # waiter of a slow full listing would start its own), so this wait is unavailable,
            # unless the leader has just published a current answer.
            cached = stored()
            try:
                if (
                    (immutable or cached["generation"] == current_generation())
                    and cached.get("revision", "") == _revision.get()
                    and 0 <= time.time() - cached["time"] < ttl
                ):
                    _cache_hit.set(True)
                    return cached["value"]
            except (KeyError, TypeError):
                pass
            return last_good(cached)
        return fetch()
    except OSError:
        return fetch()
    try:
        epoch = current_generation()
        cached = None
        try:
            cached = json.loads(path.read_text())
            if (
                (immutable or cached["generation"] == epoch)
                and cached.get("revision", "") == _revision.get()
                and 0 <= time.time() - cached["time"] < ttl
            ):
                with contextlib.suppress(OSError):
                    os.utime(path, follow_symlinks=False)
                event({"kind": "cache_hit", "read": key[0]})
                _cache_hit.set(True)
                return cached["value"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        if backing_off():
            # Checked under the lock, so no caller elects a leader after one recorded a failure.
            return last_good(cached)
        retry_unlocked = False
        refetched = False
        if coalesce_failures:
            if failure_backoff:
                try:
                    previous = json.loads(attempt.read_text())
                    started = attempt.stat().st_mtime
                    abandoned = (
                        previous.get("outcome") == "pending"
                        and previous.get("revision") == _revision.get()
                        and 0 <= time.time() - started <= DEAD_LEADER_WINDOW
                    )
                except (OSError, ValueError, AttributeError):
                    abandoned = False
                if abandoned and not published_since(started, cached):
                    # We hold the lock, so no leader is running: the last one died mid-fetch,
                    # before publishing a value or recording its failure.
                    record_failure()
                    finished("unavailable")
                    return last_good(cached)
            try:
                previous = json.loads(attempt.read_text())
                completed = previous["finished_at"]
                if (
                    previous["revision"] == _revision.get()
                    and requested_at < completed
                    and 0 <= time.time() - completed <= lock_timeout
                ):
                    if previous["outcome"] == "unavailable":
                        # Coalesce only callers that already waited for this attempt.
                        # A request starting after it ended still gets its own fetch.
                        return last_good(cached)
                    # A successful read invalidated by an overlapping write
                    # needs one new leader, not one full read per waiter.
                    refetched = previous["outcome"] == "invalidated"
                    retry_unlocked = not refetched
            except (OSError, ValueError, KeyError, TypeError):
                pass
            if not retry_unlocked:
                try:
                    # If storage cannot record completion, do not serialize network
                    # reads behind a cache that cannot publish anything.
                    atomic(attempt, {"revision": _revision.get(), "outcome": "pending"})
                except OSError:
                    retry_unlocked = True
        if not retry_unlocked:
            try:
                value = fetch()
                saved = False
                generation_current = immutable or current_generation() == epoch
                if value is not None and (generation_current or keep_base):
                    try:
                        atomic(
                            path,
                            {"time": time.time(), "generation": epoch, "revision": _revision.get(), "value": value},
                        )
                        saved = generation_current
                    except OSError:
                        pass
                if failure_backoff and (value is None or saved):
                    if value is None:
                        record_failure()
                    else:
                        with contextlib.suppress(OSError):
                            unavailable_marker.unlink(missing_ok=True)
                if saved:
                    prune_shared_cache()
                if saved and coalesce_failures:
                    with contextlib.suppress(OSError):
                        attempt.unlink(missing_ok=True)
                else:
                    # At most one replacement fetch per waiting cohort. A
                    # second overlapping write leaves no shareable inventory;
                    # later callers can try again without a parallel stampede.
                    outcome = (
                        "unavailable"
                        if value is None or refetched and not generation_current
                        else ("retry" if generation_current else "invalidated")
                    )
                    finished(outcome)
                return last_good(cached) if value is None else value
            except BaseException:
                finished("retry")
                raise
    finally:
        cm.__exit__(None, None, None)
    # Exceptions or broken cache storage must not serialize every full fetch.
    return fetch()


def stable_read(key, fetch, *, ttl: float, identity=None):
    """Share an answer about the credential itself (its login, its OAuth scopes) across the host.

    These answers do not depend on a pull request's state, so a fresh or revision-pinned read
    context must not force another request for them, and unrelated writes do not expire them: only
    the TTL does, and a different credential has its own key."""

    def read():
        _fresh.set(False)
        _revision.set("")
        _cache_only.set(False)
        return shared_read(key, fetch, ttl=ttl, identity=identity, generation_scope=["credential", *key])

    return contextvars.copy_context().run(read)


def remember_quota(record, identity):
    resource = record.get("resource")
    identity = quota_scope(identity)
    if (
        not identity
        or not isinstance(resource, str)
        or not re.fullmatch(r"[a-z_-]+", resource)
        or "reset" not in record
        or "remaining" not in record
    ):
        return
    if not all(isinstance(record[k], int) and not isinstance(record[k], bool) for k in ("remaining", "reset")):
        return
    path = root() / "quota" / identity / (resource + ".json")
    try:
        with locked(path.with_suffix(".lock")):
            try:
                prior = json.loads(path.read_text())
            except (OSError, ValueError):
                prior = {}
            if not isinstance(prior, dict) or not isinstance(prior.get("reset", 0), int):
                prior = {}
            exhausted_until = prior.get("exhausted_until", 0)
            if not isinstance(exhausted_until, (int, float)):
                exhausted_until = 0
            if record["remaining"] == 0 and record["reset"] > time.time():
                exhausted_until = max(exhausted_until, record["reset"])
            if prior.get("reset", 0) > record["reset"]:
                # Different GitHub responses have reported contradictory reset windows. A
                # live zero reading still blocks admission until its own reset; a positive
                # response with a later reset cannot erase that concrete exhaustion.
                value = prior
            else:
                # Out-of-order responses from concurrent workers cannot resurrect an exhausted bucket.
                if prior.get("reset") == record["reset"]:
                    record = {
                        **record,
                        "remaining": min(prior.get("remaining", record["remaining"]), record["remaining"]),
                    }
                value = {"remaining": record["remaining"], "reset": record["reset"]}
            atomic(path, {**value, "exhausted_until": exhausted_until})
            if record.get("status") in (403, 429) and record["remaining"] == 0:
                record_block(resource, record["reset"], identity)
    except OSError:
        pass


def record_block(resource, reset, identity=None):
    # A caller with no quota scope (gh's credential store) is refused like any other: record it
    # under the identity its fallback reads are paced on, or the stage charges the PR for the wait.
    identity = quota_scope(identity or scope()) or FALLBACK_UNSCOPED
    worker = hashlib.sha256(os.environ.get("TAUCETI_WORKER_ID", "unknown").encode()).hexdigest()
    try:
        atomic(
            root() / "blocked" / identity / (worker + ".json"),
            {"time": time.time(), "resource": resource, "reset": reset},
        )
    except OSError:
        pass


def blocking_event_since(start):
    identity = quota_scope(scope()) or FALLBACK_UNSCOPED
    worker = hashlib.sha256(os.environ.get("TAUCETI_WORKER_ID", "unknown").encode()).hexdigest()
    try:
        r = json.loads((root() / "blocked" / identity / (worker + ".json")).read_text())
        # A failed stage can finish after the reset (engine cleanup, bounded waits, or
        # publishing). The request still failed due to quota; expiry must not turn that
        # infrastructure pause into a charged PR failure. Admission uses observed_budget.
        return r if r["time"] >= start else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def blocked_since(start):
    return blocking_event_since(start) is not None


def observed_budget(env=None):
    identity = quota_scope(scope(env))
    result = {}
    if identity:
        for path in (root() / "quota" / identity).glob("*.json"):
            resource = path.stem
            if resource == "secondary":
                continue
            try:
                r = json.loads((root() / "quota" / identity / (resource + ".json")).read_text())
                if time.time() < r.get("exhausted_until", 0):
                    result[resource] = (0, r["exhausted_until"])
                elif time.time() < r["reset"]:
                    result[resource] = (r["remaining"], r["reset"])
            except (OSError, ValueError, TypeError, KeyError):
                pass
    return result


def cooldown(env=None, *, until=None):
    identity = quota_scope(scope(env))
    if not identity:
        return 0
    path = root() / "quota" / identity / "secondary.json"
    try:
        with locked(path.with_suffix(".lock")):
            try:
                state = json.loads(path.read_text())
                current = state.get("until", 0)
            except (OSError, ValueError, KeyError, TypeError):
                state, current = {}, 0
            if until is not None:
                current = max(current, until)
                atomic(path, {**state, "until": current})
            return max(0, current - time.time())
    except OSError:
        return 0


def content_throttle(text):
    """Recognize captured review anti-abuse errors, not arbitrary validation failures."""
    try:
        payload = json.loads(text[text.index("{") :])
    except (ValueError, TypeError, AttributeError):
        return False
    if not isinstance(payload, dict):
        return False
    return any(
        isinstance(e, dict)
        and (
            e.get("resource") == "PullRequestReviewComment"
            and e.get("message") == "was submitted too quickly"
            or e.get("resource") in ("PullRequestReview", "PullRequestReviewComment")
            and e.get("code") == "abuse"
        )
        for e in (payload.get("errors") or [])
    )


def secondary_result(env, *, rejected=False, retry_after=0, content_only=False):
    identity = quota_scope(scope(env))
    if not identity:
        return max(60, retry_after) if rejected else 0
    path = root() / "quota" / identity / "secondary.json"
    try:
        with locked(path.with_suffix(".lock")):
            try:
                state = json.loads(path.read_text())
            except (OSError, ValueError):
                state = {}
            if rejected:
                field, counter = ("mutation_until", "mutation_failures") if content_only else ("until", "failures")
                now = time.time()
                prior = state.get(counter, 0)
                failures = min(6, prior + 1) if state.get(field, 0) <= now else max(1, prior)
                delay = max(retry_after, min(900, 60 * 2 ** (failures - 1)))
                until = max(state.get(field, 0), now + (delay if state.get(field, 0) <= now else retry_after))
                atomic(path, {**state, "probe_until": 0, counter: failures, field: until})
                return max(1, until - now)
            # An older request cannot clear a peer's still-active rejection.
            if max(state.get("until", 0), state.get("mutation_until", 0)) <= time.time():
                atomic(
                    path,
                    {**state, "probe_until": 0, "failures": 0, "mutation_failures": 0, "until": 0, "mutation_until": 0},
                )
    except OSError:
        pass
    return max(60, retry_after) if rejected else 0


def content_write(args):
    if proxy_readonly(args):
        return False
    endpoint = api_endpoint(args) or ""
    method = next((args[i + 1].upper() for i, a in enumerate(args[:-1]) if a in ("-X", "--method")), "POST")
    if method == "DELETE":
        return False
    if endpoint == "graphql":
        query = next((a[6:] for a in args if a.startswith("query=")), "")
        return bool(
            re.search(
                r"\b(?:addComment|addPullRequestReview|addPullRequestReviewComment|submitPullRequestReview|updateIssueComment|updatePullRequestReviewComment|createIssue|createPullRequest)\s*\(",
                query,
            )
        )
    if endpoint:
        return bool(
            re.search(r"/(?:comments(?:/\d+(?:/replies)?)?|reviews(?:/\d+/events)?)$", endpoint.split("?")[0])
            or method == "POST"
            and re.fullmatch(r"repos/[^/]+/[^/]+/(?:issues|pulls)", endpoint)
        )
    return len(args) > 1 and args[0] in ("pr", "issue") and args[1] in ("create", "comment", "review")


def publication_backoff(env=None, *, identity=None) -> float:
    """Seconds this host's pacer still refuses content writes for the account after a rejection.

    A review admitted now would finish its model work and then sleep in the pacer holding its
    worker slot, so selection offers other work first while this is positive. Read-only, unlocked.
    `identity` names a pacing identity directly (the review App's), instead of `env`'s credential.
    """
    identity = identity or quota_scope(scope(env))
    if not identity:
        return 0.0
    try:
        state = json.loads((root() / "quota" / identity / "secondary.json").read_text())
        until = max(float(state.get("until") or 0), float(state.get("mutation_until") or 0))
    except (OSError, ValueError, TypeError, AttributeError):
        return 0.0
    return max(0.0, until - time.time())


# `gh` commands that only read from GitHub although `proxy_readonly` cannot replay them.
LOCAL_READS = {("pr", "checkout"), ("repo", "clone"), ("run", "download"), ("release", "download")}


def holds_for_writes(args) -> bool:
    """Whether a write hold (`mutation_until`) applies: anything that may write, when in doubt.

    A content-creation limit holds only writes, so GraphQL mutations however supplied (an inline
    document, `--input`, `-F query=@file`), any `gh api` call that is not a plain GET, reactions,
    claims and opaque `gh` commands all wait. Only requests known to read go on.
    """
    return not proxy_readonly(args) and tuple(args[:2]) not in LOCAL_READS


def write_hold(env) -> float:
    """Seconds the host still holds writes for this identity (a write rejection or its probe)."""
    identity = quota_scope(scope(env))
    if not identity:
        return 0.0
    try:
        state = json.loads((root() / "quota" / identity / "secondary.json").read_text())
        until = max(float(state.get("mutation_until") or 0), float(state.get("probe_until") or 0))
    except (OSError, ValueError, TypeError, AttributeError):
        return 0.0
    return max(0.0, until - time.time())


def mutation_slot(env):
    """Reserve one account-wide send; never hold the file lock during a request or sleep."""
    identity = quota_scope(scope(env))
    if not identity:
        return 0
    path = root() / "quota" / identity / "secondary.json"
    try:
        with locked(path.with_suffix(".lock")):
            try:
                state = json.loads(path.read_text())
            except (OSError, ValueError):
                state = {}
            now = time.time()
            blocked = max(state.get("until", 0), state.get("mutation_until", 0), state.get("probe_until", 0)) - now
            if blocked > 0:
                return blocked
            slot = max(now, state.get("next_send", 0))
            if slot > now:
                return slot - now
            state["next_send"] = now + 2
            if state.get("failures", 0) or state.get("mutation_failures", 0):
                state["probe_until"] = now + 30
            atomic(path, state)
            return 0
    except OSError:
        return 0


# While the GitHub state service is unavailable, every worker on a host falls back to direct
# reads under one account. Unpaced, the fleet spent an hour's GraphQL quota about two minutes
# after each reset (26 Nov 2026). These reads instead draw from a host-wide token bucket whose
# refill rate spreads the account's remaining quota across the time left before its reset.
FALLBACK_WINDOW = 120  # Seconds a service fallback keeps direct reads paced.
FALLBACK_BURST = 20  # Requests a host may send at once before pacing.
FALLBACK_RESERVE = 200  # Requests per bucket kept for writes and service-independent reads.
FALLBACK_NOWAIT = 60  # Longest pacing sleep for a caller that otherwise fails fast on quota.
FALLBACK_UNSCOPED = "unscoped"  # Bucket for callers whose credential gives no quota scope.
DEFAULT_LIMIT = 5000  # GitHub's hourly user quota, assumed before a response reports one.


def _float_env(name, default, low, high):
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return default
    return min(high, max(low, value)) if value == value else default


def reset_jitter() -> float:
    """Random spread for a wakeup after a quota reset, so waiting workers do not wake together."""
    import random

    return random.uniform(0, _float_env("TAUCETI_GH_RESET_JITTER", 120.0, 0.0, 900.0))


def note_fallback():
    """Record that a worker on this host is reading GitHub directly because the service failed."""
    path = root() / "fallback.json"
    now = time.time()
    try:
        if json.loads(path.read_text()).get("until", 0) > now + FALLBACK_WINDOW / 2:
            return  # Thousands of failures an hour need not each rewrite the marker.
    except (OSError, ValueError, AttributeError):
        pass
    try:
        atomic(path, {"until": now + FALLBACK_WINDOW})
    except OSError:
        pass


def fallback_active() -> bool:
    try:
        return json.loads((root() / "fallback.json").read_text()).get("until", 0) > time.time()
    except (OSError, ValueError, AttributeError, TypeError):
        return False


def opaque_buckets(args) -> tuple[str, ...]:
    """The quota buckets a non-`api` gh command spends, the one it is paced on first.

    Pull request, issue and repository commands find their object with GraphQL; `pr diff` then
    fetches the diff over REST. `repo sync` and `repo fork` are REST operations.
    """
    if args[:2] in (["repo", "sync"], ["repo", "fork"]):
        return ("core",)
    if args[:2] == ["pr", "diff"]:
        return ("graphql", "core")
    if args[:1] in (["pr"], ["issue"], ["repo"]):
        return ("graphql",)
    return ("core",)


def _fallback_path(env, resource):
    # gh can authenticate from its credential store, with no token in the environment and so no
    # quota scope. Those callers still spend quota: pace them together on one host bucket.
    identity = quota_scope(scope(env)) or FALLBACK_UNSCOPED
    return root() / "fallback-pacing" / identity / (resource + ".json")


def fallback_slot(env, resource, max_delay):
    """Reserve one paced direct read. Return (seconds to wait, whether a token was reserved).

    A reservation may run the bucket into debt, so concurrent callers queue behind each other
    rather than all waking for the same refilled token. While the account's remaining quota is
    within the reserve nothing is reserved: the caller waits for the reset and asks again, so
    waiting readers neither share one wakeup nor leave debt for the next window. A wait over
    `max_delay` reserves nothing either.
    """
    path = _fallback_path(env, resource)
    share = _float_env("TAUCETI_GH_FALLBACK_SHARE", 0.5, 0.01, 1.0)
    try:
        with locked(path.with_suffix(".lock"), timeout=5):
            try:
                state = json.loads(path.read_text())
                tokens, updated = float(state["tokens"]), float(state["updated"])
            except (OSError, ValueError, KeyError, TypeError):
                tokens, updated = float(FALLBACK_BURST), 0.0
            now = time.time()
            known = observed_budget(env).get(resource)
            if known:
                remaining, reset = known
                window = max(60.0, reset - now)
            else:
                remaining, reset, window = DEFAULT_LIMIT, None, 3600.0
            if remaining <= FALLBACK_RESERVE:
                # The rest of this window is kept for writes; the next one starts unindebted.
                atomic(path, {"tokens": min(tokens, 0.0), "updated": now})
                return max(1.0, (reset or now + 60) - now + 2) + reset_jitter(), False
            rate = share * (remaining - FALLBACK_RESERVE) / window
            tokens = min(float(FALLBACK_BURST), tokens + max(0.0, now - updated) * rate)
            delay = 0.0 if tokens >= 1 else (1 - tokens) / rate
            if delay > max_delay:
                atomic(path, {"tokens": tokens, "updated": now})
                return delay, False
            atomic(path, {"tokens": tokens - 1, "updated": now})
            return delay, True
    except LockWaitExpired:
        # Readers piling up behind a stalled holder must not all go straight to GitHub.
        return 1.0, False
    except OSError:
        return 0.0, True  # Broken local storage never blocks a read.


def fallback_charge(env, records, resource, reserved):
    """Debit the requests and GraphQL points a paced command spent beyond its one reservation."""
    spent = {}
    for record in records:
        if not isinstance(record, dict) or record.get("kind", "http") != "http":
            continue
        bucket = record.get("resource") if isinstance(record.get("resource"), str) else resource
        cost = record.get("graphql_cost") if bucket == "graphql" else None
        spent[bucket] = spent.get(bucket, 0) + (cost if isinstance(cost, int) and cost > 0 else 1)
    if reserved:
        spent[resource] = spent.get(resource, 0) - 1
    for bucket, extra in spent.items():
        if extra <= 0 or not re.fullmatch(r"[a-z_-]+", bucket):
            continue
        path = _fallback_path(env, bucket)
        try:
            with locked(path.with_suffix(".lock"), timeout=5):
                try:
                    state = json.loads(path.read_text())
                    tokens, updated = float(state["tokens"]), float(state["updated"])
                except (OSError, ValueError, KeyError, TypeError):
                    tokens, updated = float(FALLBACK_BURST), time.time()
                # Debt is repaid by the refill; it is bounded by what was actually sent.
                atomic(path, {"tokens": tokens - extra, "updated": updated})
        except OSError:
            pass


def parse_trace(stderr: str, *, identity=None, records=None) -> str:
    """Consume gh's private debug blocks; retain ordinary error text for existing retry logic."""
    clean, record, active = [], None, False
    body = ""

    def inspect_body(payload):
        if not isinstance(payload, dict):
            return
        if isinstance(payload.get("query"), str):
            record["graphql_operation"] = (
                "read" if proxy_readonly(["api", "graphql", "-f", "query=" + payload["query"]]) else "mutation"
            )
        data = payload.get("data") or {}
        limit = data.get("rateLimit") or {} if isinstance(data, dict) else {}
        charge = limit.get("cost") if isinstance(limit, dict) else None
        if isinstance(charge, int):
            record["graphql_cost"] = charge

    for line in stderr.splitlines(keepends=True):
        # gh pretty-prints both request and response JSON. Keep these bodies
        # private, bounded, and in memory; export only allow-listed metadata.
        if (
            active
            and record.get("endpoint") == "/graphql"
            and (body or line.lstrip().startswith("{"))
            and not line.startswith(("* ", "< ", "> "))
        ):
            body += line
            if not (line.rstrip() == "}" or line.lstrip().startswith("{") and line.rstrip().endswith("}")):
                if len(body) > 2_000_000:
                    body = ""
                continue
            try:
                inspect_body(json.loads(body))
                body = ""
            except ValueError:
                if len(body) > 2_000_000:
                    body = ""
            continue
        body = ""
        if line.startswith("* Request at "):
            active, record = True, {"kind": "http"}
        elif active and line.startswith("* Request to "):
            url = urlsplit(line[len("* Request to ") :].strip())
            path = url.path
            # Dynamic object IDs are grouped together. Query params can contain private search text.
            record["endpoint"] = re.sub(r"/[0-9]+(?=/|$)", "/{id}", path)
            record["host"] = url.hostname
        elif active and re.match(r"> [A-Z]+ /", line):
            record["method"] = line.split()[1]
        elif active and line.startswith("< HTTP/"):
            try:
                record["status"] = int(line.split()[2])
            except (ValueError, IndexError):
                pass
        elif active and line.lower().startswith("< x-ratelimit-"):
            name, _, value = line[2:].partition(":")
            field = name.lower().removeprefix("x-ratelimit-")
            if field in ("limit", "remaining", "reset", "used", "resource"):
                record[field] = int(value.strip()) if value.strip().isdigit() else value.strip()
        elif active and line.lower().startswith("< retry-after:"):
            record["retry_after"] = line.partition(":")[2].strip()
        elif active and line.startswith("* Request took "):
            duration = re.search(r"([0-9.]+)(ms|s)", line)
            if duration:
                record["latency_ms"] = float(duration[1]) * (1000 if duration[2] == "s" else 1)
            if record.get("endpoint") and record.get("method"):
                event(record)
                remember_quota(record, identity)
                if records is not None:
                    records.append(record)
            active, record = False, None
        elif not active:
            clean.append(line)
    # An interrupted request is still a request attempt, even without a response.
    if record and record.get("endpoint") and record.get("method"):
        event(record)
        if records is not None:
            records.append(record)
    return "".join(clean)


def shared_pr_view(args):
    """Serve scalar metadata from the existing mirror; retain CLI fallback.

    Nested CLI DTOs and complete check rollups have different contracts.
    """
    if (
        direct_reads()
        or os.environ.get("TAUCETI_GITHUB_CACHE_BYPASS") == "1"
        or os.environ.get("GH_HOST", "github.com") != "github.com"
        or args[:2] != ["pr", "view"]
    ):
        return None
    repo, number, fields = None, None, None
    i = 2
    while i < len(args):
        arg = args[i]
        if arg in ("--repo", "-R", "--json") and i + 1 < len(args):
            if arg == "--json":
                fields = args[i + 1].split(",")
            else:
                repo = args[i + 1]
            i += 2
        elif number is None and re.fullmatch(r"[1-9][0-9]*", arg):
            number = int(arg)
            i += 1
        else:
            return None  # Formatting, URL targets and extra CLI options keep their existing semantics.
    if (
        not repo
        or not number
        or not fields
        or not set(fields)
        <= {
            "number",
            "title",
            "body",
            "url",
        }
    ):
        return None
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from tauceti_worker.github_state import read

    try:
        available, row = read(repo, "pr", number=number)
    except (OSError, ValueError):
        return None
    if not available or not isinstance(row, dict) or not all(field in row for field in fields):
        return None
    event({"kind": "shared_cli_read", "operation": "pr:view", "json_fields": sorted(fields)})
    return subprocess.CompletedProcess(["gh", *args], 0, json.dumps({field: row[field] for field in fields}) + "\n", "")


def cached_metadata(args, fetch, *, env=None):
    """Coalesce the review CLI's metadata reads through the existing shared cache."""
    if len(args) not in (2, 4) or args[0] != "api" or len(args) == 4 and args[2] != "--jq":
        return None
    path = args[1]
    match = re.fullmatch(r"/?repos/([^/]+/[^/]+)/(?:commits|git/commits|git/trees)/[a-f0-9]{40}", path)
    immutable = match is not None
    recent_commits = False
    if match is None:
        # Only the advisory Roadmap cadence check during worker discovery.
        # Planning and arbitrary agent commit reads keep their fresh behavior.
        from tauceti_worker.constants import ROADMAP

        effective = os.environ if env is None else env
        match = re.fullmatch(r"/?repos/([^/]+/[^/]+)/commits\?per_page=30", path)
        if match and (
            match[1].lower() != ROADMAP.lower() or effective.get("TAUCETI_GITHUB_PHASE", "survey") != "survey"
        ):
            match = None
        recent_commits = match is not None
    if match is None:
        # This check only adds a drift warning; main can change between reviews.
        match = re.fullmatch(r"/?repos/([^/]+/[^/]+)/git/trees/main\?recursive=1", path)
    if match is None:
        return None
    identity = scope(env)
    if not identity:
        return fetch()
    attempted = None

    def read():
        nonlocal attempted
        attempted = fetch()
        if attempted.returncode == 0:
            return {"stdout": attempted.stdout, "stderr": attempted.stderr}
        return None  # A transient rejection is not immutable metadata.

    value = shared_read(
        ["cli_metadata", match[1].lower(), *args[1:]],
        read,
        identity=identity,
        ttl=86400 if immutable else 300 if recent_commits else 60,
        immutable=immutable,
    )
    return subprocess.CompletedProcess(["gh", *args], 0, **value) if value is not None else attempted


def execute(argv, *, env=None, wait: bool = False, **kwargs):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from tauceti_worker.round_phases import timed

    # Every GitHub CLI call, the agent's through the proxy included, counts toward its round.
    with timed("github"):
        return _execute_accounted(argv, env=env, wait=wait, **kwargs)


def _execute_accounted(argv, *, env=None, wait: bool = False, **kwargs):
    effective = dict(os.environ if env is None else env)
    from tauceti_worker import github_outbox

    args = argv[1:]
    context = _request_context.set({})
    stdin_body = any(
        a in ("--input", "--body-file", "-F") and i + 1 < len(args) and args[i + 1] == "-" for i, a in enumerate(args)
    ) or any(a.endswith("=@-") for a in args)
    if stdin_body and kwargs.get("input") is None and not sys.stdin.isatty():
        kwargs["input"] = sys.stdin.read()
    began = time.time()
    intent = github_outbox.prepare(argv, effective, kwargs.get("cwd"), kwargs.get("input"))
    try:
        if intent and not github_outbox.may_send(intent, effective, began):
            from tauceti_worker.config import GitHubUnavailable

            raise GitHubUnavailable(
                "GitHub publication already retained; reconciling before another attempt",
                retry_at=github_outbox.retry_at(intent),
            )
        result = cached_metadata(
            args, lambda: _execute(argv, env=env, wait=wait, _intent=intent, **kwargs), env=effective
        )
        if result is None:
            result = _execute(argv, env=env, wait=wait, _intent=intent, **kwargs)
        if intent:
            # The HTTP ledger is deliberately separate from private intent bodies.
            github_outbox.finish(
                intent,
                result,
                getattr(result, "github_records", []),
                before_request=getattr(result, "github_before_request", False),
            )
        return result
    finally:
        _request_context.reset(context)


def _execute(argv, *, env=None, wait: bool = False, _intent=None, **kwargs):
    effective = dict(os.environ if env is None else env)
    effective["GH_DEBUG"] = "api"
    args = argv[1:]
    readonly = proxy_readonly(args)
    paced = content_write(args)
    # Paced writes wait in `mutation_slot`; every other request that may write waits here.
    held = not paced and holds_for_writes(args)
    if not readonly:
        invalidate(args)
    if effective.get("TAUCETI_REAL_GH"):
        argv = [effective["TAUCETI_REAL_GH"], *argv[1:]]
    # Only direct GraphQL and quota probes can bypass a known REST block. Opaque gh commands
    # may make REST calls even when their final query is GraphQL.
    endpoint = api_endpoint(args)
    gql = endpoint == "graphql"
    query = next((a[6:] for a in argv if a.startswith("query=")), "") if gql else ""
    if gql and readonly and query and "rateLimit" not in query and "{" in query:
        measured = query.replace("{", "{rateLimit{cost remaining resetAt} ", 1)
        argv = ["query=" + measured if a == "query=" + query else a for a in argv]
    _request_context.set(
        {
            "principal": effective.get("_TAUCETI_PINNED_GITHUB_ACCOUNT")
            or "credential:" + (scope(effective) or "unknown")[:16],
            "credential_scope": (scope(effective) or "unknown")[:16],
            "operation": query_operation(query) if gql else ":".join(argv[1:3]),
            "json_fields": sorted(
                {
                    field
                    for i, arg in enumerate(args)
                    for field in (
                        args[i + 1]
                        if arg == "--json" and i + 1 < len(args)
                        else arg[7:]
                        if arg.startswith("--json=")
                        else ""
                    ).split(",")
                    if re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", field)
                }
            ),
            "query_fingerprint": hashlib.sha256(query.encode()).hexdigest()[:20] if query else None,
            "source": "direct",
            "readonly": readonly,
        }
    )
    quota_probe = endpoint == "rate_limit"
    resource = (
        "graphql"
        if gql
        else "code_search"
        if endpoint and endpoint.startswith("search/code")
        else "search"
        if endpoint and endpoint.startswith("search/")
        else "core"
    )
    buckets = (resource,)
    if endpoint is None:
        # Opaque commands report no endpoint, but their quota buckets are still known in advance:
        # a pull request view sent once GraphQL is known exhausted only spends a failed request.
        buckets = opaque_buckets(args)
        resource = buckets[0]
    started = time.monotonic()
    ceiling = min(3600, max(0, int(effective.get("TAUCETI_GH_PROXY_WAIT", "3600"))))
    sent_intent = False
    # Only a read standing in for a failed state service read is paced; reads that never asked the
    # service are not throttled by its outage. A command that met a service fallback stays paced
    # through long quota waits: the marker can expire while every reader on the host sleeps, which
    # is not evidence of recovery.
    fallback_read = readonly and not quota_probe and state_fallback_reads()
    fallback_paced = fallback_read and (_pacing_latched.get() or fallback_active())
    reserved = None
    while True:
        cooling = cooldown(effective)
        if held:
            cooling = max(cooling, write_hold(effective))
        if cooling and not quota_probe:
            if not wait or time.monotonic() - started + cooling > ceiling:
                record_block("secondary", time.time() + cooling, scope(effective))
                blocked = subprocess.CompletedProcess(
                    argv, 1, "", f"gh: secondary rate limit; Retry-After: {int(cooling) + 1}\n"
                )
                blocked.github_before_request = True
                return blocked
            time.sleep(cooling)
            # A peer may have extended the hold meanwhile.
            continue
        budget_now = observed_budget(effective)
        exhausted = [(b, budget_now[b]) for b in dict.fromkeys((resource, *buckets)) if budget_now.get(b, (1,))[0] == 0]
        known = max(exhausted, key=lambda item: item[1][1])[1] if exhausted and not quota_probe else None
        delay = max(1, known[1] - time.time() + 2) if known else 0
        if delay:
            bucket = max(exhausted, key=lambda item: item[1][1])[0]
            if not wait or time.monotonic() - started + delay > ceiling:
                record_block(bucket, known[1], scope(effective))
                blocked = subprocess.CompletedProcess(
                    argv, 1, "", f"gh: API rate limit exceeded ({bucket}); reset at {known[1]}\n"
                )
                blocked.github_before_request = True
                return blocked
            # Every worker waiting on this account sees the same reset; spread their wakeups.
            delay = min(delay + reset_jitter(), max(delay, ceiling - (time.monotonic() - started)))
            print(f"gh: API rate limit exhausted ({bucket}); waiting {int(delay)}s for reset", file=sys.stderr)
            time.sleep(delay)
            continue
        fallback_paced = fallback_paced or (fallback_read and fallback_active())
        if fallback_paced and reserved is None:
            # Optional reads yield at once, as they do for other quota waits.
            limit = ceiling - (time.monotonic() - started)
            budget = max(0, limit if wait else min(FALLBACK_NOWAIT, limit)) if retry_reads() else 0
            delay, granted = fallback_slot(effective, resource, budget)
            if not granted and delay <= 0:
                # Nothing reserved and nothing to wait for would ask again at once, forever, without
                # sending the request. Wait a moment, so the ceiling below still ends the loop.
                delay = 1.0
            if delay > budget:
                # A local, short wait: never GitHub's hourly limit. The pacing lasts only while
                # the service keeps failing, and a real exhausted quota is refused above, so a
                # caller asks again after at most FALLBACK_NOWAIT seconds instead of sleeping
                # until the bucket's projected refill.
                wait = int(max(1, min(delay, FALLBACK_NOWAIT))) + 1
                record_block("fallback", time.time() + wait, scope(effective))
                blocked = subprocess.CompletedProcess(
                    argv, 1, "", f"gh: fallback read pacing ({resource}); Retry-After: {wait}\n"
                )
                blocked.github_before_request = True
                return blocked
            if granted:
                reserved = resource
            if delay:
                time.sleep(delay)
            if delay or not granted:
                # Revalidate quota and cooldowns a peer may have recorded meanwhile, keeping
                # any reservation; an ungranted wait asks the bucket again.
                continue
        if paced:
            delay = mutation_slot(effective)
            if delay:
                if time.monotonic() - started + delay > ceiling:
                    from tauceti_worker.constants import EX_GITHUB_WAIT

                    # A pacing wait must reach the worker's infrastructure-wait
                    # path, without spending its review-error budget.
                    record_block("publication", time.time() + delay, scope(effective))
                    blocked = subprocess.CompletedProcess(
                        argv, EX_GITHUB_WAIT, "", f"gh: publication pacing; Retry-After: {int(delay) + 1}\n"
                    )
                    blocked.github_before_request = True
                    return blocked
                time.sleep(delay)
                continue
        records = []
        try:
            if _intent and not sent_intent:
                from tauceti_worker.github_outbox import sending

                sending(_intent)
                sent_intent = True
            if effective.get("_TAUCETI_REVIEW_APP_TOKEN") == "1":
                from tauceti_worker import review_app

                # A pacing wait can outlast the review App's token; send with a current one.
                effective = {**review_app.refreshed(effective), "GH_DEBUG": "api"}
            p = subprocess.run(argv, env=effective, capture_output=True, text=True, **kwargs)
        except subprocess.TimeoutExpired as e:
            raw = e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else e.stderr or ""
            e.stderr = parse_trace(raw, identity=scope(effective))
            raise
        p.stderr = parse_trace(p.stderr or "", identity=scope(effective), records=records)
        p.github_records = records
        if fallback_paced:
            fallback_charge(effective, records, resource, reserved == resource)
            reserved = None  # A retry is another request and reserves again.
        if effective.get("_TAUCETI_REVIEW_APP_TOKEN") == "1" and (
            "HTTP 401" in p.stderr or any(r.get("status") == 401 for r in records if isinstance(r, dict))
        ):
            from tauceti_worker import review_app

            review_app.invalidate(effective.get("GH_TOKEN", ""))  # The token this send used.
        if gql:
            traced = next((r["graphql_cost"] for r in reversed(records) if "graphql_cost" in r), None)
            try:
                payload = json.loads(p.stdout)
                cost = (
                    payload.get("data", {}).get("rateLimit", {}).get("cost", traced)
                    if isinstance(payload, dict) and isinstance(payload.get("data"), dict)
                    else traced
                )
                event(
                    {
                        "kind": "graphql_charge",
                        "points": cost,
                        "measured": isinstance(cost, int),
                        "bytes": len((p.stdout or "").encode()),
                    }
                )
                if isinstance(payload, dict) and payload.get("errors"):
                    p.returncode = 1
                    if any(
                        (e.get("type") or e.get("extensions", {}).get("code")) in ("RATE_LIMIT", "RATE_LIMITED")
                        for e in payload["errors"]
                        if isinstance(e, dict)
                    ):
                        p.stderr += "\ngh: API rate limit exceeded (graphql)\n"
            except (ValueError, AttributeError):
                event({"kind": "graphql_charge", "points": traced, "measured": isinstance(traced, int)})
        if not readonly:
            invalidate(args)
        # Restore a machine-readable retry hint, never the private trace or response body.
        retry = next((r.get("retry_after") for r in reversed(records) if r.get("retry_after")), None)
        if p.returncode and retry:
            p.stderr += f"\nRetry-After: {retry}\n"
        # An opaque write command may have local side effects even without a successful API
        # response. Only read commands or one explicitly rejected API request can be replayed.
        retryable = readonly or (args[:1] == ["api"] and len(records) == 1 and "--paginate" not in args)
        rejected = retryable and (
            records
            and all(r.get("status") in (403, 429) for r in records)
            or readonly
            and gql
            and p.returncode
            and "API rate limit exceeded (graphql)" in p.stderr
        )
        p.github_retry_safe = bool(rejected)
        primary = any(r.get("remaining") == 0 for r in records)
        text = (p.stderr or "") + "\n" + (p.stdout or "")
        # Successful bulk reads can contain hundreds of PR bodies. They are not
        # rate-limit errors, and applying this unbounded regex to them can take
        # minutes. Failed responses retain the same creation-cap classification.
        creation_cap = bool(
            p.returncode
            and re.search(
                r"pull.request.{0,500}(?:creation.limit|creation.cap|limit.reached)|(?:creation.limit|creation.cap).{0,500}pull.request",
                text,
                re.I,
            )
        )
        secondary = bool(
            p.returncode
            and (
                any(r.get("status") == 429 for r in records)
                or "secondary rate limit" in p.stderr.lower()
                or creation_cap
                or any(r.get("status") == 422 for r in records)
                and content_throttle(p.stdout)
            )
        )
        # GitHub's content-creation limit refuses only writes, so hold only writes: reads, claims and
        # another identity's publications keep working. A rejected read (also one inside a write
        # command, such as `gh pr comment`'s lookup) or an unknown GraphQL operation holds everything.
        refused = [r for r in records if r.get("status") == 403]
        content_only = (
            any(r.get("status") == 422 for r in records)
            and content_throttle(p.stdout)
            or (
                secondary
                and not readonly
                and not creation_cap
                and refused
                and all(
                    r.get("method") not in (None, "GET", "HEAD", "OPTIONS")
                    and (r.get("endpoint") != "/graphql" or r.get("graphql_operation") == "mutation")
                    for r in refused
                )
                and secondary_type(text) == "secondary:content"
            )
        )
        if retryable and secondary and content_only:
            rejected = True
            p.github_retry_safe = True
        if p.returncode and primary:
            # GraphQL errors can arrive with HTTP 200. The CLI still fails the logical read,
            # so record the exhaustion for stage accounting regardless of the HTTP status.
            for record in records:
                if record.get("remaining") == 0 and isinstance(record.get("reset"), int):
                    record_block(record.get("resource", resource), record["reset"], scope(effective))
        if (
            p.returncode
            and not primary
            and not secondary
            and re.search(r"\bapi rate limit(?: already)? exceeded\b", text, re.I)
        ):
            # Proxies/network failures can strip the headers. Pause briefly and recheck rather
            # than inventing an hourly reset or hammering an endpoint with an optimistic probe.
            reset = observed_budget(effective).get(resource, (0, int(time.time()) + 60))[1]
            remember_quota({"resource": resource, "remaining": 0, "reset": reset, "status": 403}, scope(effective))
            record_block(resource, reset, scope(effective))
            primary = True
        if secondary:
            delay = secondary_result(
                effective,
                rejected=True,
                retry_after=int(retry) if retry and retry.isdigit() else 0,
                content_only=content_only,
            )
            record_block("secondary", time.time() + max(1, delay), scope(effective))
            p.github_content_throttle = True
            # Preserve the shared classification for standalone callers and the durable outbox.
            if "secondary rate limit" not in p.stderr.lower():
                p.stderr += f"\ngh: secondary rate limit; Retry-After: {delay}\n"
        elif not readonly:
            if paced:
                secondary_result(effective)
            if any(r.get("status") in (401, 403) for r in records) and not primary:
                match = re.match(r"repos/([^/]+/[^/]+)/", endpoint or "")
                if match:
                    invalidate_permissions(match[1], effective)
        if p.returncode and (primary or secondary):
            if primary:
                actual = {r.get("resource", resource) for r in records if r.get("remaining") == 0} or {resource}
                resource = next((r.get("resource") for r in reversed(records) if r.get("remaining") == 0), resource)
                for bucket in actual:
                    quota_type("primary:" + bucket, records, effective)
            if secondary:
                quota_type("secondary:pr-creation-cap" if creation_cap else secondary_type(text), records, effective)
        if wait and p.returncode and secondary and rejected and not primary:
            # The next loop reserves the single mutation recovery probe.
            delay = max(1, delay)
            if time.monotonic() - started + max(1, delay) > ceiling:
                return p
            print(f"gh: secondary rate limit; waiting {max(1, delay)}s", file=sys.stderr)
            time.sleep(max(1, delay))
            continue
        if not (wait and p.returncode and rejected and primary):
            return p
        # Retry a definitively rejected command only; never replay a command that partly wrote.
        known = observed_budget(effective).get(resource)
        if not known or time.monotonic() - started + max(0, known[1] - time.time() + 2) > ceiling:
            return p


def api_endpoint(args):
    if args[:1] != ["api"]:
        return None
    value_flags = {
        "--hostname",
        "--method",
        "-X",
        "--jq",
        "-q",
        "--header",
        "-H",
        "--field",
        "-F",
        "--raw-field",
        "-f",
        "--input",
        "--cache",
        "--template",
        "-t",
    }
    skip = False
    for arg in args[1:]:
        if skip:
            skip = False
        elif arg in value_flags:
            skip = True
        elif not arg.startswith("-"):
            return arg.lstrip("/")
    return None


def query_operation(query: str) -> str:
    if re.search(r"\bmutation\b", query):
        return "mutation"
    if "headRefOid" in query and "comments{totalCount}" in query:
        return "progress"
    if "pullRequests" in query and re.search(r"states\s*:\s*\[[^\]]*\b(?:CLOSED|MERGED)\b", query):
        return "closed_prs"
    for field, operation in (
        ("pullRequests", "open_prs"),
        ("reviewThreads", "review_threads"),
        ("issueOrPullRequest", "issue_comments"),
        ("reactions", "reactions"),
        ("viewer", "identity"),
        ("status{", "statuses"),
    ):
        if field in query:
            return operation
    return "graphql_other"


def secondary_type(text: str) -> str:
    text = text.lower()
    for category, words in (
        ("content", ("content creation", "creating content", "spam", "creation cap", "too many pull requests")),
        ("concurrency", ("concurrent", "concurrency")),
        ("compute", ("cpu time", "compute", "processing time")),
        ("points", ("points per minute", "point limit")),
    ):
        if any(word in text for word in words):
            return "secondary:" + category
    return "secondary:unspecified"


def quota_type(category: str, records: list, env=None):
    """Persist first-seen quota categories with allow-listed evidence, never response bodies."""
    try:
        path = root() / "quota-types.json"
        with locked(path.with_suffix(".lock")):
            try:
                known = json.loads(path.read_text())
            except (OSError, ValueError):
                # These are the existing fleet's known categories, not newly discovered limits.
                known = {
                    name: {"existing": True, "count": 0}
                    for name in ("primary:core", "primary:graphql", "secondary:unspecified")
                }
            new = category not in known
            evidence = [
                {
                    k: r[k]
                    for k in ("endpoint", "method", "status", "resource", "remaining", "reset", "retry_after")
                    if k in r
                }
                for r in records
            ]
            prior = known.get(category, {})
            known[category] = {
                **prior,
                "first_seen": prior.get("first_seen", time.time()),
                "last_seen": time.time(),
                "count": prior.get("count", 0) + 1,
                "evidence": evidence,
            }
            atomic(path, known)
        if new:
            event({"kind": "new_quota_type", "category": category, "evidence": evidence})
            print(f"TauCeti: NEW GitHub quota category: {category}; evidence saved in {path}", file=sys.stderr)
    except OSError:
        pass


def install_proxy():
    from .config import log
    from .runtime_status import report_runtime

    try:
        _install_proxy()
    except OSError:
        event({"kind": "instrumentation_unavailable", "component": "gh_proxy"})
        # Keep quota handling in the CLI path even when its normal bin directory
        # is unavailable. Never relocate the durable publication outbox.
        import atexit
        import tempfile

        try:
            temporary_bin = Path(tempfile.mkdtemp(prefix="tauceti-gh-"))
            atexit.register(shutil.rmtree, temporary_bin, ignore_errors=True)
            _install_proxy(bindir=temporary_bin)
        except OSError:
            log("GitHub CLI instrumentation unavailable; endpoint accounting coverage is incomplete")
        else:
            log("GitHub CLI instrumentation uses a temporary launcher; endpoint accounting may be incomplete")
        report_runtime(github_instrumentation_degraded=True)
    else:
        report_runtime(github_instrumentation_degraded=False)


def _install_proxy(*, bindir=None):
    """Make host review/authoring subprocess gh traffic visible too; preserve real gh credentials."""
    os.environ.setdefault("TAUCETI_GITHUB_SHARED_DIR", str(root().resolve()))
    if not os.environ.get("TAUCETI_REAL_GH"):
        real = shutil.which("gh")
        if not real:
            return
        os.environ["TAUCETI_REAL_GH"] = real
    import shlex

    content = (
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(Path(__file__).resolve()))} --proxy "$@"\n'
    )
    # A stable directory survives HOME isolation and uvx's interpreter changes.
    # Each runtime gets its own launcher: during a live rollout several runtimes
    # run side by side, and a shared launcher would let one runtime's rounds
    # execute another runtime's gh routing code.
    if bindir is None:
        (root() / "bin").mkdir(parents=True, exist_ok=True, mode=0o700)
        bindir = root() / "bin" / hashlib.sha256(content.encode()).hexdigest()[:16]
    bindir.mkdir(parents=True, exist_ok=True, mode=0o700)
    proxy = bindir / "gh"
    if not proxy.exists() or proxy.read_text() != content:
        atomic_script = proxy.with_name("gh." + uuid.uuid4().hex)
        atomic_script.write_text(content)
        atomic_script.chmod(0o700)
        atomic_script.replace(proxy)
    os.environ["TAUCETI_GITHUB_SHARED_PACING"] = str(proxy)
    os.environ["PATH"] = str(bindir) + os.pathsep + os.environ.get("PATH", "")
    os.environ["TAUCETI_GITHUB_TRANSPORT_REV"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def migrated_history(args):
    """Compatibility bridge for host review engines, with shared history and existing jq formatting.

    Match ONLY the complete-history forms we can preserve. Unrecognized flags use the real CLI.
    Fresh history bypasses the host cache while retaining ordinary shared-service reads.
    The service applies comment webhooks; fresh must not imply a direct GitHub read.
    """
    if args[:1] != ["api"] or "--paginate" not in args:
        return None
    endpoint, jq = None, None
    i = 1
    while i < len(args):
        arg = args[i]
        if arg == "--paginate":
            pass
        elif arg in ("--jq", "-q") and i + 1 < len(args):
            i += 1
            jq = args[i]
        elif re.fullmatch(r"/?repos/[^/]+/[^/]+/(issues|pulls)/[0-9]+/comments\?per_page=100", arg):
            if endpoint is not None:
                return None
            endpoint = arg
        else:
            return None
        i += 1
    if not endpoint or (jq and not shutil.which("jq")):
        return None
    scoreboard_filter = (
        '.[] | select((.body // "") | contains("<!--tauceti-scoreboard-->")) '
        '| {id, login: (.user.login // ""), updated_at: (.updated_at // "")} | @json'
    )
    if jq not in (".[]", ".[] | @json", scoreboard_filter):
        return None  # not a general REST emulator: unknown projections need the full REST schema
    # In a wheel this file lives directly in the importable package; in a checkout likewise.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from tauceti_worker import github_transport as imported_transport
    from tauceti_worker.github import GitHub

    parts = endpoint.lstrip("/").split("/")
    client = GitHub("/".join(parts[1:3]))
    with imported_transport.read_context(fresh=True):
        rows = (client.issue_comments if parts[3] == "issues" else client.review_comments)(int(parts[4]))
    if rows is None:
        return subprocess.CompletedProcess(
            args, 1, "", "gh: GraphQL comment history unavailable; no partial result returned\n"
        )
    body = json.dumps(rows)
    if jq:
        return subprocess.run(["jq", "-c", "-r", jq], input=body, capture_output=True, text=True)
    return subprocess.CompletedProcess(args, 0, body + "\n", "")


USER_TTL = 3600  # Seconds a pinned credential's `/user` answer is shared on the host.


def pinned_login(env=None):
    """The login this process's credential was verified as at pin time, or None."""
    env = os.environ if env is None else env
    login = env.get("_TAUCETI_PINNED_GITHUB_ACCOUNT")
    if login and login == env.get("TAUCETI_GITHUB_ACCOUNT") and scope(env) == env.get("_TAUCETI_PINNED_GITHUB_SCOPE"):
        return login
    return None


def pinned_user(args):
    """Answer a plain `gh api user` for a pinned credential from a shared observation.

    The review engine asks for it on every launch to learn whose comments it may edit; the answer
    is the identity the worker verified when it pinned this credential. The whole response is kept,
    so callers reading other fields see GitHub's own object."""
    login = pinned_login()
    if not login:
        return None

    attempted = None

    def fetch():
        nonlocal attempted
        attempted = execute(["gh", *args], wait=True)
        try:
            body = json.loads(attempted.stdout or "")
        except ValueError:
            return None
        if attempted.returncode or not isinstance(body, dict) or str(body.get("login", "")).lower() != login.lower():
            return None  # Never share a failure, nor an answer naming another account.
        return {"stdout": attempted.stdout}

    value = stable_read(["pinned_user", login.lower()], fetch, ttl=USER_TTL)
    if value is None:
        return attempted  # GitHub's own answer, never a second request for it.
    return subprocess.CompletedProcess(args, 0, value["stdout"], "")


def migrated_identity(args):
    plain = args in (["api", "user"], ["api", "/user"])
    if not plain and args not in (["api", "user", "--jq", ".login"], ["api", "/user", "--jq", ".login"]):
        return None
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from tauceti_worker import review_app

    if plain:
        # Only a request the review App would send with its own token keeps GitHub's answer; any
        # other is sent as the pinned account, whose answer the shared copy already is.
        if review_app.publishing() and review_app.publication_request(args):
            return None
        return pinned_user(args)
    if review_app.publishing():
        # A review publishing through the App edits only the comments the App's bot wrote.
        bot = review_app.publishing_login()
        if bot is None:
            return subprocess.CompletedProcess(args, 1, "", "gh: review App login is not configured\n")
        return subprocess.CompletedProcess(args, 0, bot + "\n", "")
    login = pinned_login()
    if login:
        event({"kind": "cache_hit", "read": "verified_identity"})
        return subprocess.CompletedProcess(args, 0, login + "\n", "")
    return execute(
        ["gh", "api", "graphql", "-f", "query=query{viewer{login}}", "--jq", ".data.viewer.login"], wait=True
    )


def proxy_readonly(args):
    if len(args) > 1 and args[0] == "search" and args[1] in ("code", "commits", "issues", "prs", "repos"):
        return True
    if args[:1] == ["api"]:
        # A body from a file or stdin, or a field in an attached or combined form, is not inspected
        # here, so it counts as a write. gh accepts `--input=f`, `--raw-field=k=v`, `-fk=v`, `-ifk=v`.
        if any(
            a == "--input" or a not in ("-f", "-F") and re.match(r"--(?:field|raw-field|input)=|-[A-Za-z]*[fF]", a)
            for a in args
        ):
            return False
        if "graphql" in args:
            # Only a document given as a separate `-f`/`-F`/`--field`/`--raw-field` value is read.
            documents = [
                b[6:]
                for a, b in zip(args, args[1:], strict=False)
                if a in ("-f", "-F", "--field", "--raw-field") and b.startswith("query=")
            ]
            if len(documents) != 1:
                return False
            document = documents[0]
            # Literal search text and variable values can contain "mutation".
            # Only operation declarations in the explicit document determine
            # whether an exhausted request is safe to retry as a read.
            cleaned = re.sub(r'"""(?:\\.|(?!""")[\s\S])*"""|"(?:\\.|[^"\\])*"|#[^\r\n]*', " ", document)
            if not re.match(r"\s*(?:query\b|\{)", cleaned):
                return False
            depth = 0
            for match in re.finditer(r"[{}]|[A-Za-z_][A-Za-z_0-9]*", cleaned):
                token = match.group()
                if token == "{":
                    depth += 1
                elif token == "}":
                    depth -= 1
                elif token == "mutation" and depth == 0:
                    return False
            return depth == 0
        # gh uses the last method given, in any form: `-X POST`, `--method=POST`, `-XPOST`, `-X=POST`, `-iXPOST`.
        methods = []
        for i, a in enumerate(args):
            if a in ("-X", "--method"):
                methods.append(args[i + 1] if i + 1 < len(args) else "")
            elif a.startswith("--method="):
                methods.append(a.split("=", 1)[1])
            elif match := re.fullmatch(r"-[A-Za-z]*X=?(.*)", a):
                methods.append(match[1])
        if methods:
            return methods[-1].upper() in ("GET", "HEAD", "OPTIONS")
        return not any(a in ("-f", "-F", "--field", "--raw-field") for a in args)
    # `gh run watch` polls a workflow run and reports its result.
    if args[:2] == ["run", "watch"]:
        return True
    return len(args) > 1 and args[1] in ("list", "view", "status", "checks", "diff", "search")


def report(hours: float):
    from collections import Counter

    counts, hits, failures = Counter(), Counter(), Counter()
    start = time.time() - hours * 3600
    for path in (root() / "requests.previous.jsonl", root() / "requests.jsonl"):
        try:
            lines = path.read_text().splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if not isinstance(r, dict) or not isinstance(r.get("time"), (int, float)) or r["time"] < start:
                continue
            if r.get("kind") == "cache_hit":
                hits[r["read"]] += 1
            elif r.get("kind") == "http":
                key = (r.get("resource", "unknown"), r.get("method", "?"), r.get("endpoint", "?"))
                counts[key] += 1
                failures[key] += r.get("status", 0) >= 400
    print("Requests (including retries/pages; not GraphQL point charges):")
    for (resource, method, endpoint), count in counts.most_common():
        print(f"{count:7}  errors={failures[(resource, method, endpoint)]:4}  {resource:8} {method:6} {endpoint}")
    print("Shared cache hits:", dict(hits))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--proxy"]:
        # No API accounting for auth token output or interactive operations.
        args = sys.argv[2:]
        if not args or args[0] in ("auth", "help", "completion", "config", "extension") or "--web" in args:
            os.execv(os.environ["TAUCETI_REAL_GH"], ["gh", *args])
        # Writes issued outside the Python client also invalidate shared survey data.
        migrated = migrated_identity(args)
        if migrated is None and os.environ.get("TAUCETI_GITHUB_HISTORY_BRIDGE") == "1":
            migrated = migrated_history(args)
        if migrated is None:
            migrated = shared_pr_view(args)
        if migrated is not None:
            sys.stdout.write(migrated.stdout or "")
            sys.stderr.write(migrated.stderr or "")
            sys.exit(migrated.returncode)
        readonly = proxy_readonly(args)
        # Conservatively invalidate opaque CLI operations as well. Cache correctness wins over
        # retaining a hit after a child command whose write behavior cannot be proved.
        if not readonly:
            invalidate(args)
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from tauceti_worker import review_app
        from tauceti_worker.config import GitHubUnavailable
        from tauceti_worker.constants import EX_GITHUB_WAIT
        from tauceti_worker.github_outbox import NOT_POSTED
        from tauceti_worker.github_state import last_failure

        # Pace this command only when it replaces a state service read that just failed above.
        failure = last_failure()
        replaces_service = bool(failure) and failure.get("reason") != "coverage_unavailable"
        app_env = None
        try:
            app_env = review_app.request_environment(args)
            with state_fallback(replaces_service):
                p = execute(["gh", *args], env=app_env, wait=os.environ.get("TAUCETI_GITHUB_EPHEMERAL") != "1")
        except GitHubUnavailable as error:
            # The shell caller cannot catch Python exceptions. Preserve the
            # infrastructure wait marker for its owning worker's stage guard.
            record_block("publication", error.retry_at or time.time() + 60)
            p = subprocess.CompletedProcess(args, EX_GITHUB_WAIT, "", f"gh: {error}.\n{NOT_POSTED}\n")
        finally:
            if not readonly:
                invalidate(args)
        if getattr(p, "github_permanent_failure", False):
            p.returncode = 78  # Definitive rejection; the private .failed intent is retained.
        sys.stdout.write(p.stdout or "")
        sys.stderr.write(p.stderr or "")
        sys.exit(p.returncode)
    parser = argparse.ArgumentParser(description="GitHub endpoint accounting (retained records)")
    parser.add_argument("--hours", type=float, default=1)
    report(parser.parse_args().hours)
