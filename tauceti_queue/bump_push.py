"""Push fleet workers' Mathlib bump repairs to the bump branch with the queue's GitHub App.

Fleet workers run as an account with triage on the content repository, so they cannot push the
`bump-mathlib/*` branches the review bot opens. A worker that repaired such a branch pushes the result
to its own fork and asks this service, over `POST /bump-push` with its GitHub token as the bearer, to
move the bump branch there. The service pushes only when every check below holds, so the App's write
access reaches only this one narrow update (docs/queue/bump-push.md):

* the caller's login is listed in the queue configuration's `bump_push_logins`, and the source
  repository is the caller's own;
* the pull request, read fresh with the App, is open, not a draft, authored by the bump bot, has its
  head on a `bump-mathlib/` branch of the served repository at exactly `expected`, targets the
  canonical branch, and carries no pause label and no `bors-staging`;
* the commit fetched from the caller's fork, into a disposable repository and in at most
  `MAX_FETCH_BYTES`, is exactly `tip`, `expected` is its ancestor (a
  fast-forward, never a rewrite), and it adds at most `MAX_NEW_COMMITS` commits;
* the new tree changes only `TauCeti/` (no symlinks or submodules there), keeps the pins of
  `expected`, leaves the Lake configuration as on `expected` or on the merge base of `tip` and
  current main, and every other path, `.github/` included, as on `expected` or current main;
* the PR is read again right before the push, and the push itself is `fast_forward_leased`: descent and the live ref are checked again and the push
  carries the expected old value, so it can only advance the exact head the worker started from.

Errors carry a `code` the server maps to an HTTP status: `stale-head` (409) when the branch or PR
moved, `push-refused` (422) when a check refuses the content, and `PermissionError` (403) for a caller
that is not allowed. Anything else is uncertain to the worker, which reconciles before trying again.
"""

from __future__ import annotations

import logging
import os
import re
import resource
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Callable

from . import chain

log = logging.getLogger("tauceti_queue.bump_push")

BUMP_PREFIX = "bump-mathlib/"
BUMP_AUTHORS = frozenset({"tauceti-review-bot[bot]"})
PAUSE_LABELS = frozenset({"keep", "hold", "wip", "human", "on-hold", "do-not-close", "bors-staging"})
# The bot's pins are the point of a bump PR: a repair must keep them exactly as the branch has them.
PINNED = frozenset({"lake-manifest.json", "lean-toolchain"})
# The Lake configuration is not a pin: the bump never changes it, and CI (bump-guard and the config
# attestation) refuses a lakefile that differs from main or from the PR's merge base, so merging main
# must bring main's version along. A changed lakefile must be the one at the merge base of the new
# tip and main: what a merge of main brings, and not a copy of main's file without its history.
LAKE_CONFIG = frozenset({"lakefile.toml", "lakefile.lean"})
REPAIRABLE = "TauCeti/"
MAX_NEW_COMMITS = 200
MAX_FETCH_BYTES = 256 << 20  # the largest pack accepted from a caller's fork
MAX_CONCURRENT = 2  # bump pushes checked at once, across all PRs
FETCH_TIMEOUT = 600
SHA = re.compile(r"[0-9a-f]{40}")
REPOSITORY = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}")
BRANCH = re.compile(r"[A-Za-z0-9._/-]{1,200}")
REF_NAMESPACE = "refs/tauceti-queue/bump-push"


class BumpPushError(Exception):
    """A refusal with a code the server maps to an HTTP status (`server.ERROR_STATUS`)."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code


def stale(detail: str) -> BumpPushError:
    return BumpPushError("stale-head", detail)


def refused(detail: str) -> BumpPushError:
    return BumpPushError("push-refused", detail)


def parse_logins(text: str) -> frozenset[str]:
    """The configured `bump_push_logins`: comma-separated GitHub logins, compared case-insensitively."""
    return frozenset(login.strip().lower() for login in (text or "").split(",") if login.strip())


def _branch(name: object, field: str) -> str:
    if (
        not isinstance(name, str)
        or not BRANCH.fullmatch(name)
        or name.startswith(("/", "-", "."))
        or name.endswith(("/", ".", ".lock"))
        or any(part in ("", ".", "..") or part.startswith(".") for part in name.split("/"))
        or ".." in name
    ):
        raise ValueError(f"`{field}` must be a branch name")
    return name


class BumpPushService:
    """`submit(login, body)`: validate one bump repair and push it with the App (module docstring)."""

    def __init__(
        self,
        adapter,
        repository: str,
        logins: frozenset[str],
        *,
        canonical_branch: Callable[[], str] = lambda: "main",
        source_url: Callable[[str], str] = lambda repository: f"https://github.com/{repository}.git",
        authors: frozenset[str] = BUMP_AUTHORS,
    ) -> None:
        self.adapter = adapter
        self.repository = repository
        self.logins = frozenset(login.lower() for login in logins)
        self.canonical_branch = canonical_branch
        self.source_url = source_url
        self.authors = authors
        self._locks: dict[int, threading.Lock] = {}
        self._busy = threading.BoundedSemaphore(MAX_CONCURRENT)
        self._locks_guard = threading.Lock()

    @property
    def clone(self) -> str:
        clone = getattr(self.adapter, "clone_dir", None)
        if not clone:
            raise RuntimeError("bump push needs the service's content clone")
        return clone

    def _lock(self, pr: int) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(pr, threading.Lock())

    def submit(self, login: str, body: dict) -> dict:
        if not isinstance(login, str) or login.lower() not in self.logins:
            raise PermissionError(f"{login} may not submit bump repairs")
        repository = body.get("repository")
        pr = body.get("pr")
        expected, tip = body.get("expected"), body.get("tip")
        source_repository = body.get("source_repository")
        if repository != self.repository:
            raise ValueError(f"`repository` must be {self.repository}")
        if not isinstance(pr, int) or isinstance(pr, bool) or pr <= 0:
            raise ValueError("`pr` must be a positive integer")
        ref = _branch(body.get("ref"), "ref")
        if not ref.startswith(BUMP_PREFIX):
            raise PermissionError(f"only {BUMP_PREFIX}* branches are pushed")
        source_ref = _branch(body.get("source_ref"), "source_ref")
        if not isinstance(expected, str) or not SHA.fullmatch(expected):
            raise ValueError("`expected` must be a full commit SHA")
        if not isinstance(tip, str) or not SHA.fullmatch(tip) or tip == expected:
            raise ValueError("`tip` must be a full commit SHA other than `expected`")
        if not isinstance(source_repository, str) or not REPOSITORY.fullmatch(source_repository):
            raise ValueError("`source_repository` must be owner/name")
        if source_repository.split("/", 1)[0].lower() != login.lower():
            raise PermissionError("the source repository must be the caller's own")
        lock = self._lock(pr)
        if not lock.acquire(blocking=False):
            raise stale(f"another bump push for #{pr} is in progress")
        try:
            return self._submit(login, pr, ref, expected, tip, source_repository, source_ref)
        finally:
            lock.release()

    def _submit(self, login, pr, ref, expected, tip, source_repository, source_ref) -> dict:
        base_branch = self.canonical_branch() or "main"
        if self._check_pull(pr, ref, expected, tip, base_branch) == tip:
            # A replay of a push whose acknowledgement was lost: report it, push nothing.
            if self.adapter.ref_sha(self.repository, f"heads/{ref}") == tip:
                return {"pushed": True, "already": True, "pr": pr, "ref": ref, "expected": expected, "tip": tip}
            raise stale(f"#{pr}'s head is {tip[:12]} but {ref} is not")
        if not self._busy.acquire(blocking=False):
            raise stale("the bump push service is busy; try again shortly")
        namespace = f"{REF_NAMESPACE}/{pr}"
        scratch = None
        try:
            self.adapter.fetch_refs(
                self.repository,
                [f"+refs/heads/{ref}:{namespace}/branch", f"+refs/heads/{base_branch}:{namespace}/main"],
            )
            branch = chain.resolve_commit(self.clone, f"{namespace}/branch")
            if branch != expected:
                raise stale(f"{ref} is {branch[:12]}, not {expected[:12]}")
            main = chain.resolve_commit(self.clone, f"{namespace}/main")
            # The caller's objects land in a disposable repository first, bounded in size, and reach
            # the content clone only once every check has passed.
            scratch = self._scratch(expected, main)
            self._fetch_untrusted(scratch, source_repository, source_ref)
            fetched = chain.resolve_commit(scratch, "refs/source")
            if fetched != tip:
                raise stale(f"{source_repository} {source_ref} is {fetched[:12]}, not {tip[:12]}")
            self._check_history(scratch, expected, tip, main)
            self._check_tree(scratch, expected, tip, main)
            chain.git(
                self.clone,
                "fetch",
                "--no-tags",
                "--quiet",
                "--no-write-fetch-head",
                scratch,
                f"+refs/source:{namespace}/source",
            )
            # Labels, state and the base can change while the objects were fetched; the lease below
            # only protects the branch, so the PR is read once more right before the push.
            if self._check_pull(pr, ref, expected, tip, base_branch) != expected:
                raise stale(f"#{pr} moved while the repair was checked")
            result = self.adapter.fast_forward_leased(self.repository, ref, expected, tip)
        finally:
            self._drop(namespace)
            if scratch is not None:
                shutil.rmtree(scratch, ignore_errors=True)
            self._busy.release()
        if not result.ok:
            if result.actual_parent and result.actual_parent != expected:
                raise stale(f"{ref} moved to {result.actual_parent[:12]}")
            raise refused(f"GitHub refused the push: {result.error}")
        log.info("bump push: %s advanced %s #%s %s..%s", login, ref, pr, expected[:12], tip[:12])
        return {"pushed": True, "pr": pr, "ref": ref, "expected": expected, "tip": tip}

    def _check_pull(self, pr: int, ref: str, expected: str, tip: str, base_branch: str) -> str:
        """The PR's head SHA, `expected` or `tip`, after the checks of the module docstring."""
        status, live = self.adapter.client.get_json(f"repos/{self.repository}/pulls/{pr}", tolerate=(404,))
        if status == 404 or not isinstance(live, dict):
            raise LookupError(f"no pull request #{pr}")
        head, base = live.get("head") or {}, live.get("base") or {}
        user = live.get("user") or {}
        labels = {str((label or {}).get("name", "")).lower() for label in live.get("labels") or []}
        if live.get("state") != "open" or live.get("draft") is not False:
            raise refused(f"#{pr} is not an open, ready pull request")
        if user.get("type") != "Bot" or user.get("login") not in self.authors:
            raise refused(f"#{pr} is not an automatic bump")
        if (head.get("repo") or {}).get("full_name") != self.repository or head.get("ref") != ref:
            raise refused(f"#{pr}'s head is not {self.repository} {ref}")
        if (base.get("repo") or {}).get("full_name") != self.repository or base.get("ref") != base_branch:
            raise refused(f"#{pr} does not target {base_branch}")
        if labels & PAUSE_LABELS:
            raise refused(f"#{pr} is held ({', '.join(sorted(labels & PAUSE_LABELS))})")
        if head.get("sha") not in (expected, tip):
            raise stale(f"#{pr}'s head is {str(head.get('sha'))[:12]}, not {expected[:12]}")
        return head["sha"]

    def _scratch(self, expected: str, main: str) -> str:
        """A bare repository borrowing the content clone's objects, with `expected` and main as haves."""
        common = chain.git(self.clone, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
        scratch = tempfile.mkdtemp(prefix="bump-push-", dir=os.path.dirname(os.path.abspath(self.clone)))
        chain.git(scratch, "init", "--quiet", "--bare")
        with open(os.path.join(scratch, "objects", "info", "alternates"), "w") as alternates:
            alternates.write(os.path.join(common, "objects") + "\n")
        chain.git(scratch, "update-ref", "refs/have/branch", expected)
        chain.git(scratch, "update-ref", "refs/have/main", main)
        return scratch

    def _fetch_untrusted(self, scratch: str, source_repository: str, source_ref: str) -> None:
        """Fetch the caller's public fork anonymously, checking every object, in one bounded pack."""

        def limit() -> None:
            resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_FETCH_BYTES, MAX_FETCH_BYTES))

        result = subprocess.run(
            [
                "git",
                "-C",
                scratch,
                "-c",
                "fetch.fsckObjects=true",
                "-c",
                "fetch.unpackLimit=1",
                "-c",
                "credential.helper=",
                "fetch",
                "--no-tags",
                "--quiet",
                "--no-write-fetch-head",
                self.source_url(source_repository),
                f"+refs/heads/{source_ref}:refs/source",
            ],
            capture_output=True,
            text=True,
            timeout=FETCH_TIMEOUT,
            preexec_fn=limit,
            env={
                **{k: v for k, v in os.environ.items() if k in ("PATH", "SSL_CERT_FILE", "LANG")},
                "HOME": "/nonexistent",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_TERMINAL_PROMPT": "0",
            },
        )
        if result.returncode != 0:
            raise refused(
                f"cannot fetch {source_ref} from {source_repository} within {MAX_FETCH_BYTES >> 20} MiB: "
                + result.stderr.strip()[:300]
            )

    def _check_history(self, repo: str, expected: str, tip: str, main: str) -> None:
        if not chain.is_ancestor(repo, expected, tip):
            raise refused("the tip does not descend from the branch head (history may not be rewritten)")
        count = int(chain.git(repo, "rev-list", "--count", tip, f"^{expected}", f"^{main}").strip() or 0)
        if count > MAX_NEW_COMMITS:
            raise refused(f"{count} new commits; at most {MAX_NEW_COMMITS} are accepted")

    def _entries(self, repo: str, commit: str) -> dict[str, tuple[str, str]]:
        """path -> (mode, object) for every file of the commit's tree."""
        out = chain.git(repo, "ls-tree", "-r", "-z", "--full-tree", commit)
        entries = {}
        for record in out.split("\0"):
            if not record:
                continue
            meta, path = record.split("\t", 1)
            mode, _kind, oid = meta.split(" ")
            entries[path] = (mode, oid)
        return entries

    def _check_tree(self, repo: str, expected: str, tip: str, main: str) -> None:
        before, after, upstream = self._entries(repo, expected), self._entries(repo, tip), self._entries(repo, main)
        merged = None
        problems = []
        for path in sorted(set(before) | set(after)):
            new = after.get(path)
            if new == before.get(path):
                continue
            if path.startswith(REPAIRABLE):
                if new is not None and new[0] not in ("100644", "100755"):
                    problems.append(f"{path}: only regular files may be added under {REPAIRABLE}")
            elif path in PINNED:
                problems.append(f"{path}: the bump's pins must stay as the branch has them")
            elif path in LAKE_CONFIG:
                if merged is None:
                    merged = self._merged_main(repo, tip, main)
                if new != merged.get(path):
                    problems.append(f"{path}: the Lake configuration must match the branch or merged main")
            elif new != upstream.get(path):
                problems.append(f"{path}: outside {REPAIRABLE}, a file must match the branch or current main")
        if problems:
            shown = "; ".join(problems[:10]) + (f"; and {len(problems) - 10} more" if len(problems) > 10 else "")
            raise refused(shown)

    def _merged_main(self, repo: str, tip: str, main: str) -> dict[str, tuple[str, str]]:
        """The tree entries of the one merge base of `tip` and main, the base CI attests against."""
        result = chain._git(repo, "merge-base", "--all", tip, main)
        if result.returncode not in (0, 1):
            raise chain.ChainError(f"git merge-base failed ({result.returncode}): {result.stderr.strip()}")
        bases = result.stdout.split()
        if len(bases) != 1:
            raise refused(
                f"the tip has {len(bases)} merge bases with main, so its Lake configuration cannot be checked"
            )
        return self._entries(repo, bases[0])

    def _drop(self, namespace: str) -> None:
        for name in ("source", "branch", "main"):
            chain._git(self.clone, "update-ref", "-d", f"{namespace}/{name}")
