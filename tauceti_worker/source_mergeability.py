"""Resolve ambiguous native API mergeability in a private Git object store."""

from __future__ import annotations

import fcntl
import os
import subprocess
from pathlib import Path

from tauceti_tools.forge import ForgeError, RepositoryRef

from tauceti_queue.forgejo_git import ForgejoGitSource


def _local_ref(git, ref):
    """The commit `ref` names in the private store, or None when it is absent."""
    try:
        return git.local_ref_sha(ref)
    except (ForgeError, ValueError):
        return None


def _has_commit(git, sha):
    try:
        git._commit(sha)
        return True
    except (ForgeError, ValueError):
        return False


def observe(source, state, number, expected_head):
    source.validate_binding()
    row = source.live_pull(number)
    if row is None:
        return None  # unavailable, not an observation: never shared
    if row.get("state") != "open" or row.get("draft"):
        return "UNKNOWN"
    head, base = row["head"]["sha"], row["base"]["sha"]
    if head != expected_head:
        return "UNKNOWN"
    if row.get("mergeable") is True:
        return "MERGEABLE"
    if row["base"]["ref"] != os.environ.get("TAUCETI_BASE_BRANCH", "main"):
        return "UNKNOWN"
    key = (head, base)
    cache = source._mergeability_cache
    if key in cache:
        return cache[key]
    root = Path(state) / "mergeability"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    with (root / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        clone = root / "objects.git"
        if not (clone / "HEAD").is_file():
            env = {key: value for key, value in os.environ.items() if key in {"PATH", "HOME"}}
            env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_COUNT="0")
            subprocess.run(
                ["git", "init", "--bare", "--template=", str(clone)],
                env=env,
                check=True,
                capture_output=True,
                timeout=30,
            )
        git = ForgejoGitSource(source.identity, source.api, clone, token=source.api._token)
        # Retained local tips provide negotiation haves on the next fetch. The head comes from the
        # PR's head branch, which Forgejo's API reads too, never from `refs/pull/N/head`: Forgejo
        # rewrites that ref in post-receive processing, which can fail and leave it on an old
        # commit (TauCeti decision 245), so the fetched head would never match the API's.
        head_ref, base_ref = "refs/mergeability/head", "refs/mergeability/base"
        base_spec = f"+refs/heads/{row['base']['ref']}:{base_ref}"
        # The retained base is reused while it is still the API's base: most probes share one.
        base_specs = [] if _local_ref(git, base_ref) == base else [base_spec]
        fetched_head = None
        repository, branch = (row["head"].get("repo") or {}).get("full_name"), row["head"].get("ref")
        try:
            if not isinstance(repository, str) or not isinstance(branch, str):
                raise ForgeError("the PR's head repository or branch is unavailable")
            if repository.casefold() == source.repo.casefold():
                git.fetch_refs(source.repo, [f"+refs/heads/{branch}:{head_ref}", *base_specs])
            else:
                if base_specs:
                    git.fetch_refs(source.repo, base_specs)
                head_repository = RepositoryRef(source.repository.forge, repository)
                git.fetch_branch(source.repo, head_repository, branch, head_ref)
            fetched_head = git.local_ref_sha(head_ref)
        except ForgeError:
            pass  # a deleted head branch or fork; the exact head commit is fetched below
        if fetched_head != head:
            # The branch moved on since the API read, or is gone, while the base repository can
            # still serve the exact head commit (unless a branch fetch already brought it).
            base_specs = [] if _local_ref(git, base_ref) == base else [base_spec]
            missing = [] if _has_commit(git, head) else [head]
            if missing or base_specs:
                git.fetch_refs(source.repo, [*missing, *base_specs])
            fetched_head = head
        if (fetched_head, git.local_ref_sha(base_ref)) != key:
            return "UNKNOWN"
        result = git.mergeability(source.repo, head, base)
    current = source.live_pull(number)
    if current is None:
        return None
    if (current["head"]["sha"], current["base"]["sha"]) != key:
        return "UNKNOWN"
    if len(cache) >= 128:
        cache.clear()
    cache[key] = result
    return result


# How long one host's workers share a survey's answer for a PR head. A host's surveys come back to
# each ambiguous PR every two minutes or so, so a shorter window shares almost nothing. A stale
# answer costs at most this much delay: a stale conflict is refused by the launch check's own reads,
# and a PR that has newly come to conflict is offered for rebase this much later.
SHARED_SECONDS = 600


def resolve(source, state, number, expected_head, *, shared=False):
    """`observe`, or with `shared` (a survey's advisory read), the answer another worker on this host
    found for this head within SHARED_SECONDS, unless a write to the PR came since.

    Every surveying worker checks the same few ambiguous PRs, each with two fresh PR reads and a Git
    fetch, so sharing removes most of those reads. A shared answer is survey evidence (candidate
    selection, and `Counters.observe_rebase_progress`, for which a head that was mergeable within
    SHARED_SECONDS has made progress).
    The launch check (`work_units`) calls this without `shared`, so a rebase is still decided on
    the worker's own fresh reads."""
    try:
        if shared and getattr(source, "shared_inventory", False) is True:
            from . import github_transport as transport
            from .source_identity import advisory_scope

            scope = advisory_scope(source, number)
            # An unavailable check (None) is not stored, and the workers that waited for it, or
            # gave up waiting, take it as unknown rather than each starting its own check.
            result = transport.shared_read(
                [*scope, "mergeability", expected_head],
                lambda: observe(source, state, number, expected_head),
                ttl=SHARED_SECONDS,
                identity=source.cache_namespace,
                lock_timeout=60,
                generation_scope=scope,
                coalesce_failures=True,
            )
        else:
            result = observe(source, state, number, expected_head)
        return result or "UNKNOWN"
    except (ForgeError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        # Failed Git/API observation must not become rebase authority or spend a
        # model/repair allowance. The next ordinary survey can retry it.
        from .config import log

        log(f"Forgejo #{number}: mergeability observation unavailable ({type(error).__name__})")
        return "UNKNOWN"
