"""tauceti_worker.review_state — read the PR scoreboard comment (the multi-agent source of truth)
behind a short-TTL cache, with the predicates the cascade gates on."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .github_state import enabled as github_state_enabled

if TYPE_CHECKING:  # annotation only; survey is a higher layer
    from .survey import Counters

from .config import Config
from .constants import (
    COMMENTS_MEMO_S,
    SBCACHE_BACKSTOP_S,
    SBCACHE_TTL,
    SIGNED_BOARD_READS_PER_PASS,
    SIGNED_BOARD_RECHECK_S,
    SOURCE_FACTS_TTL,
)
from .github import GitHub
from .github_transport import CacheOnlyMiss, cache_hit, invalidate, read_context, shared_read
from .github_transport import scope as cache_identity
from .survey_facts import compact_meta, newest_contest, scoreboard, scoreboard_order


def signed_boards(comments, source=None):
    """`comments` without the scoreboards the signers do not count (github.board_signed), when this
    account can list the signers of the forge the comments are from (`source`, as for
    github.signer_logins). A reviewer's worker thereby selects a head whose only board is an
    outsider's, as the merge queue would have it; a contributor's worker cannot list the team and reads all. Selecting the head publishes a
    review only with a `tauceti-review` that applies the same filter to its prior board; an older
    pin reports such a head unchanged."""
    from .github import signer_logins

    return _signed(comments, signer_logins(source))


def _signed(comments, signers):
    if signers is None:
        return comments
    from .github import board_signed

    return [c for c in comments if "<!--tauceti-scoreboard-->" not in (c.get("body") or "") or board_signed(c, signers)]


# ============================================================================
# ReviewState — the PR scoreboard comment is the multi-agent source of truth; a
# short-TTL local cache fronts it. Ports gh_meta/bust_meta/ledger_*/review_* with
# the stale-but-real fallback (never serve a phantom {} over a real cached value).
# Provenance is tracked so mutating passes can refuse to act on stale data.
# ============================================================================

META_RE = re.compile(r"<!--tauceti-meta:v1 (.*?)-->", re.S)
# Contest answers the review engine posts in-thread: <!--tauceti-reply:RUBRIC:through:ID-->.
REPLY_THROUGH_RE = re.compile(r"<!--tauceti-reply:[a-z][a-z-]*:through:(\d+)-->")


def contest_answer_through(comments) -> int:
    """Highest author-reply id a contest-answer marker on this PR has closed, or 0."""
    best = 0
    for comment in comments or []:
        match = REPLY_THROUGH_RE.search((comment or {}).get("body") or "")
        if match:
            best = max(best, int(match.group(1)))
    return best


def scoreboard_at_head(comments, head: str):
    """Newest completed scoreboard whose meta `head_sha` is `head`, or None.

    `scoreboard()` returns the newest board at any head. Contest eligibility has to
    follow the verdict published at the head under review: an older board's
    `replies_through` does not answer replies posted after that earlier review.
    """
    if not head:
        return None
    marked = [
        c
        for _, c in sorted(
            (
                (index, c)
                for index, c in enumerate(comments or [])
                if "<!--tauceti-scoreboard-->" in (c.get("body") or "")
            ),
            key=lambda item: (scoreboard_order(item[1]), item[0]),
            reverse=True,
        )
    ]
    for comment in marked:
        matches = META_RE.findall(comment.get("body") or "")
        try:
            parsed = json.loads(matches[-1]) if matches else None
        except ValueError:
            continue
        if isinstance(parsed, dict) and parsed.get("mode") != "init" and str(parsed.get("head_sha") or "") == head:
            return parsed
    return None


def contest_is_pending(reply, meta, head: str, *, marker_through: int = 0, published_at=None, parse_time=None) -> bool:
    """Whether `reply` is an author contest the published verdict at `head` has not answered.

    The review engine's preparation check uses the current-head scoreboard's
    `replies_through`. A contest-answer marker is the same watermark written on the
    thread. A board for another head is ignored: its watermark belongs to that earlier
    review. When neither watermark is available, a reply older than `published_at`
    was already present for the round that recorded the unchanged verdict.
    """
    if not isinstance(reply, dict) or not isinstance(reply.get("id"), int):
        return False
    through = None
    if isinstance(meta, dict) and str(meta.get("head_sha") or "") == head:
        value = meta.get("replies_through")
        if isinstance(value, int):
            through = value
    if isinstance(marker_through, int) and marker_through > 0:
        through = marker_through if through is None else max(through, marker_through)
    if through is not None:
        return reply["id"] > through
    if published_at is None:
        return True
    created = parse_time(reply.get("created_at")) if parse_time else None
    return created is not None and created >= int(published_at)


@dataclass
class Meta:
    data: dict
    # "fresh"       — read from GitHub during this pass
    # "assumed"     — served from cache because the PR's `updatedAt` has not moved (see observe)
    # "stale"       — a fetch failed and a prior value was served instead
    # "missing"     — a successful read found no scoreboard
    # "fetch_failed"— a fetch failed with nothing cached to fall back on
    # "deferred"    — a cache-only pass had no current observation of this PR: unknown
    # Only `fresh` may authorize a mutation. `assumed` is deliberately NOT `fresh`: the `updatedAt`
    # rule cannot see a DELETED comment, so a board that was deleted or forged could be served under
    # it for up to the backstop. Triage tolerates that; spending money on it does not.
    provenance: str


class _Deferred(Exception):
    """A cache-only pass may not read this PR remotely."""


class _Unread(Exception):
    """The PR's comments could not be read."""


class CacheOnly:
    """Mark a pass that answers from current observations only.

    The survey refreshes the host-shared index first (refresh_index), so classification needs no
    remote read; a PR that refresh could not read is reported as `deferred`, never read here.
    Forced reads, which dispatch uses before acting, are never cache-only.
    """

    def __init__(self):
        self.deferred: set[int] = set()
        self.meta: dict[int, tuple[str, Meta]] = {}


def shared_index_root() -> Path:
    """The host's review-state index: one observation per PR and (updatedAt, head), shared by every
    worker on the host that reads the same source with the same credential."""
    from .github_transport import root

    return root() / "review-index"


_POLICIES: dict[tuple[str, int], object] = {}


def _review_policy(cfg):
    """The review engine's `runner/admission_policy.py`: from the checkout reviews run (so a row is
    required only when our own review would add it), else the pinned installed engine, else None.
    The checkout is only read here, never fetched; its module is reloaded when the file changes."""
    import importlib.util

    try:
        from .review_runtime import engine_directory

        path = engine_directory(cfg) / "runner" / "admission_policy.py"
        key = (str(path), path.stat().st_mtime_ns)
    except (AttributeError, TypeError, OSError):
        key = None
    if key is not None:
        if key not in _POLICIES:
            try:
                spec = importlib.util.spec_from_file_location("_tauceti_review_admission_policy", key[0])
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
            except Exception:  # an unreadable checkout is a missing one; reviews report it themselves
                module = None
            _POLICIES.clear()
            _POLICIES[key] = module
        if _POLICIES[key] is not None:
            return _POLICIES[key]
    try:
        from runner import admission_policy
    except ImportError:
        return None
    return admission_policy


def phased_rubrics(cfg, source, pr: int) -> list[str]:
    """The rubrics the review policy phases in for PR `pr` of `source`'s repository (`PHASED_RUBRICS`
    in TauCetiReview's admission_policy.py), named as the merge queue names it: the qualified key of
    a direct source, else the `owner/name` of a GitHub one. Empty when the policy predates the table
    or the repository is unknown."""
    phased = getattr(_review_policy(cfg), "with_phased_rubrics", None)
    repository = getattr(getattr(source, "repository", None), "key", None) or getattr(source, "repo", None)
    if phased is None or not isinstance(repository, str) or not repository:
        return []
    try:
        return list(phased([], repository, pr))
    except Exception:
        return []


class ReviewState:
    def __init__(self, cfg: Config, gh: GitHub):
        self.cfg = cfg
        self.gh = gh
        self._direct_source = getattr(gh, "direct_source", False) is True
        self.sbcache = cfg.sbcache
        if self._direct_source:
            # Numeric PRs, logins and worker IDs are not repository/credential
            # boundaries. Recovered sidecars must remain in the source scope.
            if not re.fullmatch(r"[0-9a-f]{64}", gh.cache_namespace):
                raise ValueError("direct source cache namespace must be a qualified identity digest")
            # One index per host and (source, credential): an observation any worker reads serves
            # every worker, so each PR change costs the host one read rather than one per worker.
            index = getattr(cfg, "review_index", None)
            self.sbcache = (index if index is not None else self.sbcache / "sources") / gh.cache_namespace
        self._comments: dict[int, tuple[float, list[dict] | None, bool]] = {}
        self._observed: dict[int, str] = {}
        self._survey_facts: dict[int, dict] = {}
        self._signer_memo: tuple = (float("-inf"), None)
        self._signed_reads = 0
        self._budget: CacheOnly | None = None
        # PRs whose newest thread read failed; refresh_index counts these, not the absence of an
        # indexed thread (a read the shared read cache answered is not re-indexed, by design).
        self.thread_failures: set[int] = set()

    @contextlib.contextmanager
    def cache_only(self):
        """Answer this pass from current observations only; see CacheOnly."""
        budget = CacheOnly()
        previous, self._budget = self._budget, budget
        try:
            yield budget
        finally:
            self._budget = previous

    def _budgeted(self, pr: int, read, force: bool):
        """Run `read` normally, or from cache only in a cache-only pass (_Deferred on a miss)."""
        budget = None if force else self._budget
        if budget is None:
            return read()
        try:
            with read_context(cache_only=True):
                return read()
        except CacheOnlyMiss:
            budget.deferred.add(pr)
            raise _Deferred from None

    def current(self, pr: int, *, contest: bool = False) -> bool:
        """Whether the index holds an observation entitled to answer for this PR's current state."""
        sc = self._sidecar(self._contest_path(pr) if contest else self._key_path(pr), pr)
        return sc is not None and ("contest" in sc if contest else sc.get("status") in ("present", "missing"))

    @contextlib.contextmanager
    def refresh_lock(self, timeout: float):
        """Hold the host's refresh lock for this index, so one worker reads each changed PR while
        the others wait and then reuse its observations. Yields False when the wait expired."""
        from .github_transport import LockWaitExpired, locked

        lock = locked(self.sbcache.parent / (self.sbcache.name + ".refresh.lock"), timeout=timeout)
        try:
            lock.__enter__()
        except LockWaitExpired:
            yield False
            return
        try:
            yield True
        finally:
            lock.__exit__(None, None, None)

    def seed_survey(self, rows=()):
        """Facts last only for this pass. Force reads and post-write busts bypass them."""
        self._signed_reads = 0
        if self._direct_source:
            # Existing survey facts are GitHub-service records with no qualified
            # source/credential provenance. They cannot entitle this reader.
            self._survey_facts = {}
            return
        self._survey_facts = {row["pr"]["number"]: row["review"] for row in rows}

    def observe(self, prs) -> None:
        """Record each PR's `updatedAt` from the survey's own list query, as the freshness key for the
        comment reads below.

        A PR's comments cannot change without GitHub moving this clock, so an unmoved clock means a
        cached read is still the right answer and the round can skip the fetch. That is what takes the
        survey's per-PR reads off the SIZE of the project and onto its rate of CHANGE: of ~100 open PRs,
        a handful move between rounds and the rest are free.

        REPLACES rather than merges, so the map always describes the pass that is running: a PR that has
        left the open list must go back to being unobserved rather than keep an answer from a previous
        pass. An empty `updated_at` is not recorded — "no clock" has to read as "cannot tell", which
        falls back to the plain TTL, not as a key that might match another blank."""
        # A native source also keys on the head: its clock is the only freshness evidence, and a
        # push that left it unmoved must still not reuse the previous head's review state.
        seen = {
            p.number: f"{p.updated_at}|{getattr(p, 'head_oid', '')}" if self._direct_source else p.updated_at
            for p in prs
            if getattr(p, "updated_at", "")
        }
        # Drop memoized comments for any PR whose clock moved. The memo exists to coalesce the two
        # readers inside ONE pass; carried across a change it would hand a stale response to the fetch
        # that a moved clock just forced, and that response would then be written under the NEW key and
        # entitled for the whole backstop — the one way a wrong answer could outlive the thing that
        # should have corrected it.
        for number, key in list(self._observed.items()):
            if seen.get(number) != key:
                self._comments.pop(number, None)
        self._observed = seen

    def _cache_path(self, pr: int) -> Path:
        return self.sbcache / f"{pr}.json"

    def _key_path(self, pr: int) -> Path:
        return self.sbcache / f"{pr}.key.json"

    def _contest_path(self, pr: int) -> Path:
        return self.sbcache / f"{pr}.contest.json"

    def _sidecar(self, path: Path, pr: int) -> dict | None:
        """A sidecar that is still ENTITLED to answer for `pr`: same `updatedAt` as this pass observed,
        and inside the backstop. None when it cannot answer, whatever the reason.

        The record is SELF-CONTAINED: it carries the payload it is entitled to serve, not a pointer to
        `<pr>.json`. Two files cannot be replaced as one, so a key paired with a payload written by a
        different process at a different `updatedAt` would entitle data nobody ever read together.
        `<pr>.json` still exists, written after, for the stale-on-fetch-failure path and for an operator
        reading the cache by hand; nothing entitled is ever served out of it. Separate files per reader
        keep two processes sharing a worker id (a round and the dashboard) off each other's half."""
        # The shared service can observe deletions and reactions without a PR updatedAt change.
        # Let it answer each pass instead of hiding those changes behind this local age cache.
        if self._direct_source and not self.gh.binding_current():
            return None
        if self._uses_state_service():
            return None
        key = self._observed.get(pr)
        if not key:
            return None
        try:
            sc = json.loads(path.read_text() or "{}")
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(sc, dict) or sc.get("updated_at") != key:
            return None
        fetched = sc.get("fetched_at")
        backstop = SOURCE_FACTS_TTL if self._direct_source else SBCACHE_BACKSTOP_S
        if not isinstance(fetched, (int, float)) or not 0 <= time.time() - fetched < backstop:
            return None  # also rejects a future timestamp: a clock we cannot place is not a fresh one
        return sc if not self._direct_source or self.gh.binding_current() else None

    def _write_sidecar(self, path: Path, pr: int, payload: dict, *, observed_at=None) -> None:
        """Atomically, and only ever after a SUCCESSFUL read. A failed fetch must leave the previous key
        in place: advancing it would let the next pass treat the failure as a confirmed answer."""
        fetched = time.time() if observed_at is None else observed_at
        payload = {**payload, "updated_at": self._observed.get(pr, ""), "fetched_at": fetched}
        try:
            if self._direct_source:
                self._write_source_cache(
                    path,
                    payload,
                    prune=path != self._key_path(pr) or payload.get("status") != "present",
                    observed_at=fetched,
                )
                return
            self.sbcache.mkdir(parents=True, exist_ok=True)
            # A temp name unique per WRITE, not per process: `status`, the dashboard and a round can
            # share a worker id, and the dashboard refreshes on a background thread, so neither a
            # shared path nor a per-pid one keeps two writers out of the same temp file.
            tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
            tmp.write_text(json.dumps(payload) + "\n")
            os.replace(tmp, path)
        except (OSError, ValueError):
            pass  # a cache we cannot write is a slow round, not a wrong one

    def _prune_source_cache(self):
        if self._direct_source:
            from .forgejo_reads import prune_state_cache

            marker = self.sbcache.parent / ".pruned"
            try:
                if 0 <= time.time() - marker.stat().st_mtime < 300:
                    return  # one bounded sweep per five minutes, not one per write
            except OSError:
                pass
            # Three files per open PR for every PR on the host; stay well above the live set so a
            # pass never evicts its own observations.
            prune_state_cache(self.sbcache.parent, max_files=32768, max_bytes=512 * 1024 * 1024)
            with contextlib.suppress(OSError):
                marker.touch()

    def _write_source_cache(self, path, value, *, prune=True, observed_at=None, wait=False):
        """Private atomic source cache writes, without following a target symlink."""
        self.sbcache.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = os.open(self.sbcache, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        temporary = path.with_suffix(f".{uuid.uuid4().hex}.tmp").name
        observed_at = time.time() if observed_at is None else observed_at
        try:
            os.fchmod(directory, 0o700)
            # Serialize only local atomic replacements. No network read holds
            # this lock; using the directory avoids persistent lock files.
            # A tombstone waits for the lock: it must land, or an older read could republish.
            fcntl.flock(directory, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                if os.stat(path.name, dir_fd=directory, follow_symlinks=False).st_mtime > observed_at:
                    return  # An independently fetched later observation won.
            except FileNotFoundError:
                pass
            descriptor = os.open(
                temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory
            )
            with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                output.write(json.dumps(value, ensure_ascii=False, allow_nan=False) + "\n")
            os.utime(temporary, (observed_at, observed_at), dir_fd=directory, follow_symlinks=False)
            os.replace(temporary, path.name, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            try:
                try:
                    os.unlink(temporary, dir_fd=directory)
                except FileNotFoundError:
                    pass
            finally:
                os.close(directory)
        if prune:
            self._prune_source_cache()

    def _issue_comments(self, pr: int, *, force: bool = False) -> tuple[list[dict] | None, bool]:
        """Memoize legacy reads within a pass; direct sources own their bounded cache."""
        if self._direct_source and not self.gh.binding_current():
            return None, False
        # Direct sources already provide bounded coalescing and failure handling.
        # Retaining whole histories here would defeat that cache's byte bound.
        hit = None if force or self._direct_source else self._comments.get(pr)
        if hit and time.time() - hit[0] < COMMENTS_MEMO_S:
            return hit[1], hit[2]
        with read_context(fresh=force, revision=self._observed.get(pr, "")):
            cs = self.gh.issue_comments(pr)
            reused = cache_hit()
        if not self._direct_source:
            self._comments[pr] = (time.time(), cs, reused)
        return cs, reused

    def _uses_state_service(self):
        return not self._direct_source and github_state_enabled()

    def _signers(self):
        """Whose boards this reader counts on its forge, or None when it counts every account's."""
        from .github import signer_logins

        at, signers = self._signer_memo
        if time.time() - at >= 60:  # one answer per pass, not one shared-cache read per PR
            signers = signer_logins(self.gh)
            self._signer_memo = (time.time(), signers)
        return signers

    @staticmethod
    def _signed_by(signers):
        return None if signers is None else hashlib.sha256("\n".join(sorted(signers)).encode()).hexdigest()[:16]

    def _meta(self, data, provenance):
        if self._direct_source and not self.gh.binding_current():
            return Meta({}, "fetch_failed")
        return Meta(data, provenance)

    def _signed_from_facts(self, pr: int, facts: dict, signers) -> Meta:
        """The newest counted scoreboard of a PR whose survey facts report a board.

        The facts reduce every account's boards. Where they name the board's author and that
        account signs, the board is the answer. Otherwise the PR's comments say whether the newest
        counted board reads the same as that one, differently, or does not exist, and the host
        keeps the answer so that each is read once. Every answer holds only while the facts report
        this board, the signers are these and the PR has not changed: a signer's new board may read
        exactly like the outsider's the facts already showed. Each is asked again after
        SIGNED_BOARD_RECHECK_S regardless, since deleting a board moves no clock, and the signed
        copy of a board may be deleted while an outsider's identical one stays.
        """
        meta = facts["meta"]
        author = facts.get("meta_author")
        if isinstance(author, str) and author.lower() in signers:
            return self._meta(meta, "fresh")
        board = hashlib.sha256(json.dumps(meta, sort_keys=True).encode()).hexdigest()[:16]
        clock = self._observed.get(pr, "")
        key = ["signed-board", getattr(self.gh, "repo", ""), pr, board, self._signed_by(signers), clock]
        # Spread the rechecks: the answers of a host's first passes were all kept within minutes.
        recheck = SIGNED_BOARD_RECHECK_S * (1 + pr % 97 / 97) if clock else SBCACHE_TTL

        def settle():
            comments, _ = self._issue_comments(pr)
            if comments is None:
                raise _Unread
            found = scoreboard(_signed(comments, signers))
            if found is not None and compact_meta(found) == meta:
                return {"same": True}
            return {"meta": found}

        try:
            with read_context(cache_only=True):
                answer = shared_read(key, settle, ttl=recheck, immutable=True)
        except CacheOnlyMiss:
            if self._budget is not None:
                self._budget.deferred.add(pr)
                raise _Deferred from None
            # A worker with no cache identity keeps nothing, so a cap would never let it catch up.
            if cache_identity() is not None:
                if self._signed_reads >= SIGNED_BOARD_READS_PER_PASS:
                    raise _Deferred from None
                self._signed_reads += 1
            answer = shared_read(key, settle, ttl=recheck, immutable=True)
        if answer.get("same"):
            return self._meta(meta, "fresh")
        if answer["meta"] is None:
            return self._meta({}, "missing")
        return self._meta(answer["meta"], "assumed")

    def gh_meta(self, pr: int, *, force: bool = False) -> Meta:
        budget = self._budget
        if budget is None:
            return self._gh_meta(pr, force=force)
        key = self._observed.get(pr, "")
        if force:
            budget.meta.pop(pr, None)
            return self._gh_meta(pr, force=True)
        # One answer per PR per budgeted pass: the clean-head and blocking predicates each re-ask.
        memo = budget.meta.get(pr)
        if memo is not None and memo[0] == key:
            return memo[1]
        meta = self._gh_meta(pr)
        budget.meta[pr] = (key, meta)
        return meta

    def _gh_meta(self, pr: int, *, force: bool = False) -> Meta:
        """Newest scoreboard's <!--tauceti-meta:v1 {...}--> JSON, identified by the <!--tauceti-scoreboard-->
        marker, with TTL cache.

        We DON'T gate on the comment author's repo association. `author_association` is viewer-dependent:
        a reviewer who is a PRIVATE org member reads as MEMBER to themselves but as CONTRIBUTOR/NONE to an
        outside contributor, so an association filter silently discarded legitimate scoreboards for every
        unprivileged contributor (Bryan's PR #470: a real kim-em scoreboard, four blocking rubrics, that
        his worker treated as "no scoreboard at this head" — so `fix` never ran). Unlike the merge
        queue, which counts only boards by `@TauCetiProject/reviewers` members and the review Apps
        (tauceti_queue/signers.py), a contributor's worker reads every marked board: its account cannot
        list that team. A reviewer's worker drops non-members' boards first (`_signed`), on either
        forge and whether or not the survey supplied facts, so an outsider's green board does not
        mark a head reviewed here. A FETCH FAILURE with a prior cache value →
        serve the stale value (stale-but-real beats a phantom '{}'); a SUCCESSFUL fetch that finds no scoreboard
        returns '{}' even with a cache, so a scoreboard that was deleted/edited away (or a forged one a
        worker briefly cached) can't be served as fresh past the TTL.
        """
        started = time.time()
        if self._direct_source and not self.gh.binding_current():
            return self._meta({}, "fetch_failed")
        if force:
            self._survey_facts.pop(pr, None)
        signers = self._signers()
        facts = self._survey_facts.get(pr)
        if facts and facts.get("issue_complete"):
            meta = facts.get("meta")
            if meta is None:
                return self._meta({}, "missing")
            if signers is None:
                return self._meta(meta, "fresh")
            try:
                return self._signed_from_facts(pr, facts, signers)
            except _Deferred:
                return self._meta({}, "deferred")
            except _Unread:
                return self._meta({}, "fetch_failed")
        cache = self._cache_path(pr)
        sc = None if force else self._sidecar(self._key_path(pr), pr)
        if sc is not None and sc.get("signers") != self._signed_by(signers):
            sc = None  # read under another signer set
        if sc is not None:
            # The PR has not changed since this was read, so re-reading it would return the same answer.
            # `assumed`, not `fresh` — and a recorded ABSENCE stays an absence: a cached `missing` must
            # not come back as a present-but-empty scoreboard, which reads as a real one to callers.
            if sc.get("status") == "present" and isinstance(sc.get("meta"), dict):
                return self._meta(sc["meta"], "assumed")
            if sc.get("status") == "missing":
                return self._meta({}, "missing")
        if not force and not self._uses_state_service() and not self._observed.get(pr) and cache.exists():
            # No clock to compare against (a caller outside a survey pass): the plain TTL, as before.
            # `assumed`, not `fresh` — it was not read from GitHub during this pass, and `fresh` is the
            # word the mutating path trusts.
            age = time.time() - cache.stat().st_mtime
            cached = self._load(cache)
            ttl = min(SBCACHE_TTL, self.gh.ttl) if self._direct_source else SBCACHE_TTL
            if age < ttl and cached is not None and (not self._direct_source or age >= 0):
                return self._meta(cached, "assumed")

        try:
            comments, reused = self._budgeted(pr, lambda: self._issue_comments(pr, force=force), force)
        except _Deferred:
            return self._meta({}, "deferred")
        fetch_failed = comments is None
        if comments is not None:
            comments = _signed(comments, signers)
        # Source timestamps are normalized to fixed-width UTC by the adapter.
        # Stable timestamp sorting in the reducer then breaks ties by native ID.
        if self._direct_source and comments is not None:
            comments = sorted(comments, key=lambda comment: comment["id"], reverse=True)
        data = scoreboard(comments)

        if data is None:
            # Serve a prior value ONLY on a fetch failure (transient); a successful fetch that parsed no
            # scoreboard means there genuinely isn't one now — don't keep serving a now-absent meta.
            prior = self._load(cache) if fetch_failed else None
            if prior is not None:
                return self._meta(prior, "stale")
            if not fetch_failed:
                # A confirmed absence is worth caching: without it, every pass re-reads every PR that
                # has no scoreboard yet, which is most of a healthy queue. Drop the payload with it —
                # left behind, the TTL path would keep serving a board we just confirmed is gone.
                if not self._direct_source or not reused:
                    self._write_sidecar(
                        self._key_path(pr),
                        pr,
                        {"status": "missing", "signers": self._signed_by(signers)},
                        observed_at=started if self._direct_source else None,
                    )
                cache.unlink(missing_ok=True)
            return self._meta({}, "fetch_failed" if fetch_failed else "missing")
        if self._direct_source and reused:
            return self._meta(data, "assumed")  # Do not reset a reused observation's disk TTL.
        self._write_sidecar(
            self._key_path(pr),
            pr,
            {"status": "present", "meta": data, "signers": self._signed_by(signers)},
            observed_at=started if self._direct_source else None,
        )
        try:  # the legacy copy: the stale-on-failure fallback reads it, nothing entitled does
            if self._direct_source:
                self._write_source_cache(cache, data, prune=False, observed_at=started)
            else:
                self.sbcache.mkdir(parents=True, exist_ok=True)
                cache.write_text(json.dumps(data) + "\n")
        except (OSError, ValueError):
            pass
        finally:
            self._prune_source_cache()
        return self._meta(data, "assumed" if reused else "fresh")

    @staticmethod
    def _load(cache: Path) -> dict | None:
        """The cached meta, or None when there isn't a usable one. `{}` is a legitimate scoreboard (an
        engine that posted a skeleton), so it must not double as the couldn't-read sentinel."""
        try:
            data = json.loads(cache.read_text() or "null")
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def bust(self, pr: int) -> None:
        """Forget everything about this PR: the meta, both sidecars, and the in-memory comment memo.

        The memo matters as much as the files. bust() is called right after the worker itself posts,
        and a memo left warm would rebuild the cache from the comments as they were BEFORE that post,
        re-caching the state we just invalidated."""
        if self._direct_source:
            self.gh.invalidate(pr)
        else:
            invalidate()
        self._cache_path(pr).unlink(missing_ok=True)
        if self._direct_source:
            # The index is shared: a peer's read that started before this write could still land
            # and republish the old state. A newer tombstone makes _write_source_cache refuse it.
            now = time.time()
            for path in (self._key_path(pr), self._contest_path(pr)):
                try:
                    self._write_source_cache(path, {"status": "invalidated"}, prune=False, observed_at=now, wait=True)
                except (OSError, ValueError):
                    path.unlink(missing_ok=True)
        else:
            self._key_path(pr).unlink(missing_ok=True)
            self._contest_path(pr).unlink(missing_ok=True)
        self._comments.pop(pr, None)
        self._survey_facts.pop(pr, None)
        if self._budget is not None:
            self._budget.meta.pop(pr, None)

    # --- predicates over the meta (the cascade's clean-head / blocking rules) ---
    def published_at_head(self, pr: int, head: str, *, force: bool = False) -> Meta:
        """The newest completed scoreboard published at `head`, ignoring boards for other heads.

        Survey facts keep the newest board at any head. A reviewer worker may then replace
        that with an older signed board. Contest eligibility follows the verdict at this
        head, which is what the review engine's preparation check reuses.
        """
        if force:
            self._survey_facts.pop(pr, None)
        facts = None if force else self._survey_facts.get(pr)
        if facts and facts.get("issue_complete"):
            meta = facts.get("meta") if isinstance(facts.get("meta"), dict) else {}
            if str(meta.get("head_sha") or "") == head:
                return self._meta(compact_meta(meta) or meta, "fresh")
            # Complete facts keep only the newest board. If that board is for another
            # head, this head has no published verdict in the survey snapshot.
            return self._meta({}, "missing")
        try:
            comments, _ = self._issue_comments(pr, force=force)
        except _Deferred:
            return self._meta({}, "deferred")
        if comments is None:
            return self._meta({}, "fetch_failed")
        found = scoreboard_at_head(comments, head)
        if found is None:
            return self._meta({}, "missing")
        return self._meta(compact_meta(found) or found, "fresh")

    def contest_marker_through(self, pr: int, *, force: bool = False) -> int:
        """Highest reply id closed by a contest-answer marker, or 0 if unread or none."""
        if force:
            self._survey_facts.pop(pr, None)

        def read():
            with read_context(fresh=force, revision=self._observed.get(pr, "")):
                return self.gh.review_comments(pr)

        try:
            comments = self._budgeted(pr, read, force)
        except _Deferred:
            return 0
        if comments is None:
            return 0
        return contest_answer_through(comments)

    def board_reviewed_at(self, pr: int, head: str, meta: dict | None = None) -> bool:
        """Whether `meta` is a completed published verdict for `head`."""
        meta = meta if isinstance(meta, dict) else {}
        if meta.get("mode") == "init" or str(meta.get("head_sha") or "") != head:
            return False
        states = meta.get("states") or {}
        if states:
            phased = phased_rubrics(getattr(self, "cfg", None), getattr(self, "gh", None), pr)
            states = {**dict.fromkeys(phased, "absent"), **states}
            completed = {"green", "blocking_request", "blocking_block"}
            allowed = completed | (
                {"stale"} if any(v in ("blocking_request", "blocking_block") for v in states.values()) else set()
            )
            if "blocking_block" in states.values():
                allowed.add("absent")
            return all(v in allowed for v in states.values())
        runs = meta.get("runs") or []
        if runs and all(r.get("verdict") != "error" for r in runs):
            phased = phased_rubrics(getattr(self, "cfg", None), getattr(self, "gh", None), pr)
            return not (set(phased) - {r.get("rubric") for r in runs})
        return False

    def ledger_clean_head(self, pr: int) -> str:
        meta = self.gh_meta(pr).data
        if meta.get("mode") == "init":
            return ""
        states = meta.get("states") or {}
        if states:
            # The merge queue requires a rubric the review policy is phasing in for this PR, so a
            # scoreboard without its row (from an engine that predates it) leaves the head unreviewed:
            # our engine adds the row, keeping the other reviewer's approvals at this head.
            phased = phased_rubrics(getattr(self, "cfg", None), getattr(self, "gh", None), pr)
            states = {**dict.fromkeys(phased, "absent"), **states}
            # Carried verdicts can complete a head without generating any new runs.
            completed = {"green", "blocking_request", "blocking_block"}
            # Adverse findings defer stale approvals; a block also defers absent rubrics.
            allowed = completed | (
                {"stale"} if any(v in ("blocking_request", "blocking_block") for v in states.values()) else set()
            )
            if "blocking_block" in states.values():
                allowed.add("absent")
            return str(meta.get("head_sha") or "") if all(v in allowed for v in states.values()) else ""
        runs = meta.get("runs") or []
        if runs and all(r.get("verdict") != "error" for r in runs):
            phased = phased_rubrics(getattr(self, "cfg", None), getattr(self, "gh", None), pr)
            if set(phased) - {r.get("rubric") for r in runs}:
                return ""
            return str(meta.get("head_sha") or "")
        return ""

    def ledger_approved(self, pr: int, head: str) -> bool:
        """Whether review approved `head`: every rubric, including any the policy is phasing in for
        this PR, has an affirmative verdict at it. Stricter than `not ledger_blocking`, which also
        lets stale (carried-forward) rubrics and errored runs through. A scoreboard that could not be
        read says nothing. The fix-round cap resets on this (peer_claims.note_approved_head)."""
        meta = self.gh_meta(pr)
        if meta.provenance in ("stale", "fetch_failed", "missing"):
            return False
        data = meta.data
        if not head or str(data.get("head_sha") or "") != head or data.get("mode") == "init":
            return False
        phased = phased_rubrics(getattr(self, "cfg", None), getattr(self, "gh", None), pr)
        states = data.get("states") or {}
        if states:
            return not (set(phased) - set(states)) and all(v == "green" for v in states.values())
        runs = data.get("runs") or []
        return (
            bool(runs)
            and all(r.get("verdict") == "approve" for r in runs)
            and not (set(phased) - {r.get("rubric") for r in runs})
        )

    def review_rounds(self, pr: int, counters: Counters) -> int:
        # Prefer full_rounds (full review passes; excludes reply/contest rounds) so an author's
        # back-and-forth never eats the review-round budget; fall back to the raw round count. Guard
        # each against a null/str meta value (an old or malformed scoreboard) rather than coercing
        # it to 0, which would silently reset the budget.
        m = self.gh_meta(pr).data
        total = m.get("full_rounds")
        if not isinstance(total, int):
            total = m.get("round", 0)
        if not isinstance(total, int):
            total = 0
        base = counters.read(f"round-base-{pr}")
        return max(0, total - base)

    def newest_contest_reply(self, pr: int, *, force: bool = False):
        """The newest author CONTEST reply on this PR's rubric threads, or None. A contest reply has
        its `in_reply_to_id` pointing at a thread root carrying a `<!--tauceti-rubric:NAME-->`
        marker. Our own comments are dropped by MARKER, never by author login: a contest answer
        carries `tauceti-reply:` and a root carries `tauceti-rubric:`, so both are skipped, while a
        human contest (even one sharing the worker's login) is never wrongly dropped. "Newest" is by
        the monotonic comment `id` (not the second-resolution timestamp, which can't separate two
        replies in one second). Its creation time is returned for review-affinity aging. Returns
        {'id', 'rubric', 'created_at'} of the newest such reply."""
        if force:
            self._survey_facts.pop(pr, None)
        facts = self._survey_facts.get(pr)
        if facts and facts.get("review_complete"):
            return facts.get("contest")
        sc = None if force else self._sidecar(self._contest_path(pr), pr)
        if sc is not None and "contest" in sc:
            return sc["contest"]

        started = time.time()

        def read():
            with read_context(fresh=force, revision=self._observed.get(pr, "")):
                return self.gh.review_comments(pr), cache_hit()

        try:
            rcs, reused = self._budgeted(pr, read, force)
        except _Deferred:
            return None  # unread this survey; dispatch re-reads contests for the PR it selects
        if rcs is None:
            self.thread_failures.add(pr)
            return None  # a fetch FAILURE answers nothing and must not be cached as "no contest"
        self.thread_failures.discard(pr)
        best = self._newest_contest(rcs)
        if not (self._direct_source and reused):  # as for scoreboards: do not reset a reused observation's age
            self._write_sidecar(
                self._contest_path(pr),
                pr,
                {"status": "present" if best else "missing", "contest": best},
                observed_at=started if self._direct_source else None,
            )
        return best

    @staticmethod
    def _newest_contest(rcs: list[dict]):
        """The newest contest reply in a PR's review comments; the pure part of newest_contest_reply."""
        return newest_contest(rcs)

    def ledger_blocking(self, pr: int, head: str) -> bool:
        # Consult the durable per-rubric `states`, not just the latest round's `runs`. A reply/partial
        # round only re-runs some rubrics, so `runs` can show an approve for one rubric while another
        # rubric is still `blocking_request` in `states` — keying on `runs` would miss it and `fix`
        # would never address the blocking rubric (the PR strands). `states` is the same signal CI's
        # close reads, so the two agree. Falls back to `runs` only for an older scoreboard with no
        # `states` map. A rubric blocks unless it is green or stale (a carried-forward approval).
        m = self.gh_meta(pr).data
        if str(m.get("head_sha") or "") != head:
            return False
        states = m.get("states") or {}
        if states:
            return any(v not in ("green", "stale") for v in states.values())
        runs = m.get("runs") or []
        return any(r.get("verdict") not in ("approve", "error") for r in runs)
