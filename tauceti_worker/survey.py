"""tauceti_worker.survey — classify every open PR per work-kind into the read-only Survey that the
picker, `status`, and the TUI all consume."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import math
import os
import random
import re
import secrets
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

from tauceti_tools.forge import RepositoryRef
from tauceti_tools.roadmap_labels import label_key

from . import incidents, peer_claims
from .bump_push import service as bump_push_service
from .config import (
    Config,
    log,
    own_branches,
    progress_skip,
    progress_strategy,
    roadmap_only,
    roadmap_skip,
)
from .config import max_open_prs as configured_max_open_prs
from .constants import (
    AUTO_STAGES,
    BUMP_HEAD_PREFIX,
    CONTEST_CLAIM_TTL,
    EX_NOPROGRESS,
    LINT_REPAIR_HEAD_PREFIX,
    MAX_BUMP_ATTEMPTS,
    MAX_BUMP_PR_ATTEMPTS,
    MAX_CI_ATTEMPTS,
    MAX_CI_PR_ATTEMPTS,
    MAX_FIX_ATTEMPTS,
    MAX_LINT_REPAIR_ATTEMPTS,
    MAX_LINT_REPAIR_PR_ATTEMPTS,
    MAX_PROGRESS_ERRORS,
    MAX_REBASE_ATTEMPTS,
    MAX_REVIEW_CONTESTS,
    MAX_REVIEW_CONTESTS_PER_RUBRIC,
    MAX_REVIEW_ERRORS,
    PROGRESS,
    PROGRESS_ATTEMPT_GAP,
    PROGRESS_ERROR_KEY,
    PROGRESS_FLAGS_KEY,
    PROGRESS_REF,
    PROGRESS_TTL,
    REVIEW_AFFINITY_GRACE_S,
    REVIEW_AGE_CAP_S,
    REVIEW_AGE_SCALE_S,
    REVIEW_ERROR_BACKOFF_S,
    STATUS_LABELS,
    TAUCETI,
    TAUCETI_OWNER,
)
from .github import GitHub, GitHubError, _parse_iso8601, can_push, me
from .github_state import StateQueryError
from .review_state import Meta, ReviewState
from .survey_facts import in_scope, roadmap_focuses, target_focuses

# ============================================================================
# Counters — existing integer files plus atomic rebase progress checkpoints.
# ============================================================================


class AttemptsUnavailable(ValueError):
    """An attempt counter exists but no count could be read from it."""


class RebaseBudgetUnavailable(AttemptsUnavailable):
    """Existing retry evidence could not be read safely."""


# The attempt budgets of the branch-writing stages, the provider-outage refunds charged against them,
# the rebase checkpoint that rebase budget keys derive from, and the head a last fix-ci attempt pushed.
SHARED_ATTEMPT_RE = re.compile(
    r"(?:fix|ci|bump|lint-repair)-\d+-\w+|(?:ci|bump|lint-repair)-pr-\d+|rebase-pr-\d+(?:-\w+)?"
    r"|infra-(?:fix|fix-ci|rebase|bump|lint-repair)-\d+|rebase-progress-\d+\.json"
    r"|ci-main-merge-\d+\.json"
)
# The GitHub repository whose shared counters sit at the top of the directory; another TAUCETI_REPO
# keeps them in `github/<owner>/<name>/`.
DEFAULT_TAUCETI = "TauCetiProject/TauCeti"

# How long an engine "already published at this head" result suppresses re-dispatching a PR whose
# review history is incomplete. A new push changes the head and is reviewed at once; the TTL bounds
# how late a contest reply on such a PR is noticed while its history is still being filled in.
UNCHANGED_REVIEW_TTL = peer_claims.UNCHANGED_REVIEW_TTL_S

COMPLETED_PREFIX = "done-"

# A shared counter: its number, then the stamp of the last worker to write it, `<number>-<generation>`.
SHARED_COUNT_RE = re.compile(r"(\d+)(?: (\d+)-([0-9a-f]{16}))?", re.ASCII)

# What `checkpoint_counters` saves of each counter: its value, and the net charges this process has made
# to it by budget generation.
SavedCounters = dict[str, tuple[int, dict[str, int]]]


def checkpoint_counters(counters, names) -> SavedCounters:
    take = getattr(counters, "checkpoint", None)
    return take(names) if take else {name: (counters.read(name), {}) for name in names}


def restore_counters(counters, saved: SavedCounters) -> None:
    """Undo the attempts charged since `checkpoint_counters`, leaving a refund already made in place."""
    restore = getattr(counters, "restore", None)
    if restore:
        restore(saved)
        return
    for name, (value, _charges) in saved.items():
        counters.write(name, min(value, counters.read(name)))


def settle_counters(counters, saved: SavedCounters) -> None:
    settle = getattr(counters, "settle", None)
    if settle:
        settle(saved)


def completed_attempts(counters, name: str, *, charged: bool = False, rebase_pr: int | None = None) -> int:
    """Attempts on `name` whose stage has finished: a peer's attempt still in progress may yet be refunded.
    `charged`: the calling stage has charged its own attempt to `name`, which is left out. `rebase_pr`:
    the pull request whose rebase budget `name` was; none count once a checkpoint has renewed that budget."""
    completed = getattr(counters, "completed", None)
    if completed:
        return completed(name, charged=charged, rebase_pr=rebase_pr)
    return max(0, counters.read(name) - charged)


def charge_attempts(counters, limits: dict[str, int | None]) -> bool:
    """Charge one attempt to each counter; False, with nothing charged, if another worker sharing the
    counters spent one of the limits since the survey. `None` is no limit. Raises AttemptsUnavailable,
    with nothing charged, when a count cannot be read."""
    charge = getattr(counters, "charge", None)
    if charge:
        return charge(limits)
    for name in limits:
        counters.write(name, counters.read(name) + 1)
    return True


def ci_budget_completed(counters, pr: int, head: str, *, charged: bool = False) -> bool:
    """Whether `head`'s or `pr`'s fix-ci budget is spent in completed attempts: one a peer still has in
    progress may yet be refunded. `charged`: the calling stage has charged its own attempt, and asks
    whether that one, once completed, spends a budget."""
    budgets = ((f"ci-{pr}-{head[:12]}", MAX_CI_ATTEMPTS), (f"ci-pr-{pr}", MAX_CI_PR_ATTEMPTS))
    return any(completed_attempts(counters, name, charged=charged) + charged >= limit for name, limit in budgets)


def ci_failure_recurred_after_main_merge(counters, pr: int, head: str) -> bool:
    """Whether `head` is the one the last fix-ci attempt pushed after merging the base branch.

    A red build on that head is a failure that recurred after a repair attempt and a main merge, so
    it is evidence for closing the PR, once the closure confirms it is the same failure the attempt
    set out to repair (`ci_failure_signature`). A fresh head without such an attempt, a head whose
    only failure predates the attempt, or a head already found to fail differently, is not."""
    recorded = getattr(counters, "ci_main_merge_head", None)
    return bool(head) and recorded is not None and recorded(pr) == head


def ci_closure_supported(survey) -> bool:
    """Whether a spent red-CI PR in `survey` may be closed automatically: on GitHub only, for now.

    The closure's evidence (the `build` status rows and their verdicts, the base compare, the push
    receipt) is read from GitHub. A Forgejo source's spent red-CI PR stays open, as every spent
    red-CI PR did before; Forgejo support is to follow separately."""
    return not hasattr(survey, "source_repository")


# PR CI's `build` status descriptions (TauCetiTools' pr-build.yml) that are a completed verdict on the
# head's own sources. Anything else is not evidence for closing a PR: infrastructure, a build that never
# ran, a check that did not complete or asks for a re-run, a check whose description also covers its
# own failure to execute (the import header preflight, both shim expiry checks), and any description
# PR CI adds later. The build verdict itself has one residual ambiguity: a Lean process killed in a way
# CI does not classify as infrastructure (memory, say) is reported the same way. A description may
# carry a suffix after "; " (bors staging's repair-output note), so each is matched as a prefix.
CI_FAILURE_VERDICTS = (
    "sandboxed build, audit, or simp-NF lint failed",
    "a pre-build source check failed",
)


def ci_failure_signature(state, description) -> str:
    """What failed, as PR CI's `build` status names it, if it is a completed verdict on the head.

    The matching `CI_FAILURE_VERDICTS` entry, or "" for anything else (a state other than failure, or a
    description not on that list). Two heads with the same signature failed in the same stage of the
    same check; an empty signature is never evidence for closing a PR."""
    from tauceti_tools.self_tested import red_build

    text = " ".join(str(description or "").split())
    if str(state or "").lower() != "failure" or not red_build(state, text):
        return ""
    return next((verdict for verdict in CI_FAILURE_VERDICTS if text.startswith(verdict)), "")


class Counters:
    """Integer files in the worker's state directory.

    With TAUCETI_SHARED_ATTEMPTS_DIR set, the names matching SHARED_ATTEMPT_RE live in that directory,
    which every worker naming it reads and charges. There `write` applies the caller's change, the
    difference from this process's last `read`, under the directory's lock, and lowers a counter by no
    more than this process has added to it: a refund hands back the caller's own charge and leaves
    what peers charged meanwhile. A counter there that exists but cannot be read raises
    AttemptsUnavailable and is never replaced; only a missing one is 0.

    An operator resets a shared counter by deleting its file or changing its number, perhaps while an
    attempt charged to it is in progress. The first charge after that begins a new generation of the
    budget, and a charge is refunded to, or completed in, only the generation it was made in.

    The shared files keep these rules. Whoever writes one holds the directory's lock from its first read
    to its last write.
    - A counter holds the attempts charged in its current generation and not refunded: in progress, ended,
      or abandoned by a worker that was stopped. `charge` adds an attempt to all of its counters, within
      their limits, or to none. Only the process that charged an attempt hands it back.
    - `done-<counter>` holds the attempts of that generation whose stage ended with the attempt still
      charged. Only `settle` adds to it, and never an attempt that was not made: a charge that failed, or
      one that was to be handed back. After a reset it may hold more until the next charge, so no more
      attempts count as completed than the counter holds.
    - `rebase-progress-<PR>.json` names the rebase budget the pull request has now. It moves only to a
      head that turned green later, and no pull request is closed on the attempts of another budget. An
      attempt is charged to the budget its survey found, even if that is renewed before the charge.
    - `ci-main-merge-<PR>.json` names the head the last fix-ci attempt pushed after merging the base branch.
      Every attempt charged later drops it, whichever worker makes it.
    A failure or a stopped worker can leave a counter too high or a completed count too low, not the
    reverse. That can keep a pull request open and without repairs until someone resets the counter; it
    cannot close one, nor allow more attempts than the budget.
    """

    def __init__(self, cfg: Config):
        self.state = cfg.state
        shared = os.environ.get("TAUCETI_SHARED_ATTEMPTS_DIR", "").strip()
        self._shared_root = Path(shared) if shared else None
        self.shared = self._shared_root
        if self._shared_root is not None and self.state.parent.name == "sources":
            # A forge source's state is `sources/<repository digest>` (worker_sources.source_config), and
            # the digest names the same repository on every host.
            self.shared = self._shared_root / "sources" / self.state.name
        elif self._shared_root is not None and TAUCETI.casefold() != DEFAULT_TAUCETI.casefold():
            # Another GitHub repository (TAUCETI_REPO) numbers its pull requests independently.
            self.shared = self._shared_root.joinpath("github", *TAUCETI.casefold().split("/"))
        self._seen: dict[str, int] = {}
        self._added: dict[str, dict[str, int]] = {}
        # Shared counters still charged for an attempt this process's current stage did not make.
        self._unmade: set[str] = set()

    def _store(self, name: str) -> Path:
        shared = self.shared is not None and SHARED_ATTEMPT_RE.fullmatch(name.removeprefix(COMPLETED_PREFIX))
        return self.shared if shared else self.state

    @contextlib.contextmanager
    def _locked(self):
        self._make_shared()
        # The lock is on the directory itself: every user who can list it can take it.
        lock = os.open(self.shared, os.O_RDONLY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield
        finally:
            os.close(lock)

    def read(self, name: str) -> int:
        value = self._seen[name] = self._read(name)
        return value

    def _read(self, name: str) -> int:
        return self._load(name)[0]

    def _load(self, name: str) -> tuple[int, str]:
        """`name`'s count and, for a shared counter, its budget generation: "" when its file is missing or
        its number was changed by hand, until the next charge begins a new one."""
        store = self._store(name)
        # Taken for 0, an unreadable count would reopen a budget the workers have spent, and the next
        # charge would replace it. Among a worker's own counters only the rebase budget is this strict.
        unavailable = None
        if name.startswith("rebase-pr-"):
            unavailable, what = RebaseBudgetUnavailable, "rebase counter"
        elif store is not self.state:
            unavailable, what = AttemptsUnavailable, f"shared attempt counter {name}"
        try:
            txt = (store / name).read_text().strip()
        except FileNotFoundError:
            return 0, ""
        except (OSError, UnicodeError):
            if unavailable:
                raise unavailable(f"{what} is unreadable") from None
            return 0, ""
        if store is not self.state:
            if not (counter := SHARED_COUNT_RE.fullmatch(txt)):
                raise unavailable(f"{what} is malformed")
            count, stamped, generation = counter.groups()
            return int(count), generation if stamped == count else ""
        if unavailable and not (txt.isascii() and txt.isdigit()):
            raise unavailable(f"{what} is malformed")
        return int(txt) if txt.isdigit() else 0, ""

    def write(self, name: str, value: int) -> None:
        self._write(name, value)

    def _write(self, name: str, value: int) -> int:
        if self._store(name) is self.state:
            self._atomic_write(name, str(value))
            return value
        with self._locked():
            loaded = self._load(name)
            stored = self._apply({name: loaded}, value - self._seen.get(name, loaded[0]))[name]
        self._seen[name] = value
        return stored

    def _apply(self, loaded: dict[str, tuple[int, str]], change: int) -> dict[str, int]:
        """Change the counters just `loaded` under the lock, all of them or none: if a file operation
        fails, or a signal unwinds it, those already replaced are put back. Returns their numbers."""
        changed = {}
        for name, (stored, generation) in loaded.items():
            step = change if change > 0 else -min(-change, stored, self._added.get(name, {}).get(generation, 0))
            if step > 0:
                self._drop_stale_completions(name, stored, generation)
            if step:
                changed[name] = (stored + step, generation or secrets.token_hex(8), step)
        replaced: list[str] = []
        try:
            self._replace_files({name: self._stamped(*new[:2]) for name, new in changed.items()}, replaced)
        except BaseException:
            replaced[:] = [name for name in replaced if not self._put_back(name, *loaded[name])]
            raise
        finally:
            # Only a published change is this process's: `settle` counts what it added as attempts made.
            for name in replaced:
                _count, generation, step = changed[name]
                added = self._added.setdefault(name, {})
                added[generation] = added.get(generation, 0) + step
        return {name: changed[name][0] if name in changed else loaded[name][0] for name in loaded}

    @staticmethod
    def _stamped(count: int, generation: str) -> str:
        return f"{count} {count}-{generation}" if generation else str(count)

    def _put_back(self, name: str, stored: int, generation: str) -> bool:
        """Return a counter to what `_load` found in it; False if its changed file could not be replaced."""
        replaced: list[str] = []
        with contextlib.suppress(OSError):
            if stored or generation:
                self._replace_files({name: self._stamped(stored, generation)}, replaced)
            else:
                (self._store(name) / name).unlink(missing_ok=True)
                replaced.append(name)
        return bool(replaced)

    def _charged_since(self, charges: dict[str, int], name: str, generation: str) -> int:
        """This process's net charge to `name` in `generation` since `checkpoint` saved `charges`."""
        return self._added.get(name, {}).get(generation, 0) - charges.get(generation, 0)

    def _drop_stale_completions(self, name: str, stored: int, generation: str) -> None:
        """Lower `name`'s completed count to the `stored` attempts charged to it. More than that were
        completed only before someone reset the counter, by deleting its file or lowering its number,
        and would count as attempts of the new budget once enough new ones are charged."""
        done = COMPLETED_PREFIX + name
        if stored:
            try:
                if self._read(done) > stored:
                    self._atomic_write(done, str(stored))
                return
            except AttemptsUnavailable:
                if generation:
                    return  # not reset, so not stale: `completed` takes it for 0, and `settle` leaves it alone
                # It may hold too many, and be readable again once new attempts are charged.
        (self._store(done) / done).unlink(missing_ok=True)

    def checkpoint(self, names) -> SavedCounters:
        """Each counter's value and this process's net charges to it, for `restore` and `settle`."""
        self._unmade.difference_update(names)
        return {name: (self.read(name), dict(self._added.get(name, {}))) for name in names}

    def refund_failed(self, name: str, error: Exception) -> None:
        """Let the caller of a refund to `name` that raised `error` go on with the decline or pause it was
        refunding for. The attempt is not completed: `settle` hands it back or leaves it charged. A
        worker's own counter that cannot be written still raises."""
        if isinstance(error, OSError) and not self.shares(name):
            raise error
        self._unmade.add(name)
        log(f"  {self._failure(name, error)}; nothing is refunded to it")

    @staticmethod
    def _failure(name: str, error: Exception) -> str:
        if isinstance(error, OSError):
            return f"shared attempt counter {name} cannot be written ({error.strerror or error})"
        return str(error)

    def restore(self, saved: SavedCounters) -> None:
        """Hand back what this process charged since `checkpoint`; a private counter returns to at most
        its checkpoint value, and a shared one keeps whatever peers charged or refunded meanwhile. One
        that was reset since the charge has nothing to hand back."""
        for name, (value, charges) in saved.items():
            try:
                if self._store(name) is self.state:
                    self.write(name, min(value, self.read(name)))
                    continue
                with self._locked():
                    loaded = self._load(name)
                    change = min(0, -self._charged_since(charges, name, loaded[1]))
                    self._seen.update(self._apply({name: loaded}, change))
            except (AttemptsUnavailable, OSError) as error:
                self.refund_failed(name, error)

    def settle(self, saved: SavedCounters) -> None:
        """Record what this process still has charged since `checkpoint` as completed attempts. One
        charged before the counter was reset is no attempt of the budget that is there now. One that was
        not made, but could not be handed back, is handed back now or stays charged, never completed."""
        for name, (_value, charges) in saved.items():
            if self._store(name) is self.state:
                continue
            if not any(self._charged_since(charges, name, generation) > 0 for generation in self._added.get(name, {})):
                continue
            done = COMPLETED_PREFIX + name
            unmade = name in self._unmade
            try:
                with self._locked():
                    loaded = self._load(name)
                    if (attempts := self._charged_since(charges, name, loaded[1])) <= 0:
                        continue
                    if unmade:
                        self._seen.update(self._apply({name: loaded}, -attempts))
                    else:
                        self._atomic_write(done, str(self._read(done) + attempts))
                if unmade:
                    log(f"  {name}: the attempt that was not made is refunded now")
            except (AttemptsUnavailable, OSError) as error:
                # The stage's own result stands.
                kept = (
                    "the attempt that was not made stays charged" if unmade else "the finished attempt is not recorded"
                )
                log(f"  {self._failure(name, error)}; {kept}")

    def completed(self, name: str, *, charged: bool = False, rebase_pr: int | None = None) -> int:
        """`completions` of one counter. A count that cannot be read is 0: it closes no pull request
        and makes no attempt the last."""
        try:
            return self.completions((name,), charged=charged, rebase_pr=rebase_pr)[name]
        except AttemptsUnavailable:
            return 0

    def completions(self, names, *, charged: bool = False, rebase_pr: int | None = None) -> dict[str, int]:
        """In the shared directory, the attempts on each counter whose stage has settled; otherwise the
        counter itself, less the caller's own unfinished attempt when it has `charged` one. A shared
        counter that was reset leaves its `done-` count behind until the next charge, so no more attempts
        are completed than the counter holds. With `rebase_pr`, none are unless `names` holds the rebase
        budget that pull request has now.

        Everything is read under one lock. Read one by one, a `done-` count from before a reset and a
        charge made after it could add up to a spent budget that never was; so could a rebase budget's
        key, once a checkpoint has renewed it, and an attempt that ended after that."""
        shared = any(self._store(name) is not self.state for name in names)
        try:
            with self._locked() if shared else contextlib.nullcontext():
                if rebase_pr is not None and self.rebase_budget_key(rebase_pr) not in names:
                    return dict.fromkeys(names, 0)
                return {name: self._completed(name, charged) for name in names}
        except OSError as error:
            raise AttemptsUnavailable(f"shared attempt directory is unavailable ({error.strerror})") from None

    def _completed(self, name: str, charged: bool) -> int:
        count = self._read(name) - charged
        if self._store(name) is not self.state:
            count = min(count, self._read(COMPLETED_PREFIX + name))
        return max(0, count)

    def shares(self, name: str) -> bool:
        """Whether other workers charge and refund `name` too."""
        return self._store(name) is not self.state

    def _make_shared(self) -> None:
        self._shared_root.mkdir(parents=True, exist_ok=True)
        mode = stat.S_IMODE(self._shared_root.stat().st_mode)
        directory = self._shared_root
        for part in self.shared.relative_to(self._shared_root).parts:
            directory = directory / part
            try:
                directory.mkdir()
            except FileExistsError:
                continue
            # Workers of other users write here too: give it the shared directory's mode, not the umask's.
            directory.chmod(mode)

    def _atomic_write(self, name: str, text: str) -> None:
        self._replace_files({name: text}, [])

    def _replace_files(self, texts: dict[str, str], replaced: list[str]) -> None:
        """Replace files of one store, adding the name of each to `replaced` once it is. All are written
        out before the first is replaced, so a full disk stops them together."""
        if not texts:
            return
        store = self._store(next(iter(texts)))
        if store is self.shared:
            self._make_shared()
        else:
            store.mkdir(parents=True, exist_ok=True)
        temporary: dict[str, Path] = {}
        try:
            for name, text in texts.items():
                with tempfile.NamedTemporaryFile(mode="w", dir=store, prefix=f".{name}-", delete=False) as target:
                    temporary[name] = Path(target.name)
                    target.write(text)
                    target.flush()
                    os.fsync(target.fileno())
                if store is self.shared:
                    # Peers of another user must read the file; the directory's mode says who they are.
                    os.chmod(temporary[name], store.stat().st_mode & 0o666)
            for name, written in temporary.items():
                os.replace(written, store / name)
                replaced.append(name)
            directory = os.open(store, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            for written in temporary.values():
                try:
                    written.unlink(missing_ok=True)
                except OSError:
                    pass

    def incr(self, name: str) -> int:
        return self._write(name, self.read(name) + 1)

    def charge(self, limits: dict[str, int | None]) -> bool:
        """Count one attempt on every counter in `limits`. In the shared directory the counters are
        checked against their limits and charged under one lock, and none is charged when one is spent,
        cannot be read (AttemptsUnavailable) or cannot be written (OSError)."""
        shared = {name: limit for name, limit in limits.items() if self._store(name) is not self.state}
        if shared:
            try:
                with self._locked():
                    loaded = {name: self._load(name) for name in shared}
                    if any(limit is not None and loaded[name][0] >= limit for name, limit in shared.items()):
                        return False
                    self._seen.update(self._apply(loaded, 1))
            except BaseException:
                # The attempt will not be made. `settle` must not complete it on a counter that is still
                # charged because it could not be put back.
                self._unmade.update(shared)
                raise
        for name in limits:
            if name not in shared:
                self.incr(name)
        return True

    def record_unchanged_review(self, pr: int, head: str, *, at: float | None = None) -> None:
        """Remember that the review engine, in a round started at `at`, found this head's verdict
        already published."""
        stamp = time.time() if at is None else at
        self._atomic_write(f"review-unchanged-{pr}.json", json.dumps({"head": head, "at": stamp}))

    def unchanged_review_recent(self, pr: int, head: str, ttl: float = UNCHANGED_REVIEW_TTL) -> bool:
        """Whether the engine recently found `head`'s verdict already published. A partial history
        cannot show that, so without this record the same PRs are re-dispatched on every pass."""
        return self.unchanged_review_at(pr, head, ttl) is not None

    def unchanged_review_at(self, pr: int, head: str, ttl: float = UNCHANGED_REVIEW_TTL) -> float | None:
        """When the engine found `head`'s verdict already published, if that is recent; else None."""
        try:
            value = json.loads((self.state / f"review-unchanged-{pr}.json").read_text())
            at = float(value["at"])
        except (OSError, ValueError, TypeError, KeyError):
            return None
        return at if value.get("head") == head and 0 <= time.time() - at < ttl else None

    def foreign_repair_launched(self, pr: int) -> bool:
        # An unreadable/malformed receipt still consumes the optional canary.
        return (self.state / f"rebase-foreign-launch-{pr}.json").exists()

    def record_foreign_repair_launch(self, pr: int, head: str, evidence: str, main: str) -> None:
        self._atomic_write(
            f"rebase-foreign-launch-{pr}.json",
            json.dumps({"pr": pr, "head": head, "evidence_main": evidence, "integration_main": main}),
        )

    def record_ci_main_merge(self, pr: int, *, start: str, head: str, base: str, main: str, failure: str) -> None:
        """Remember that a fix-ci attempt launched at head `start`, failing with `failure` (its
        `ci_failure_signature`), pushed `head`, which contains `main`, the tip of the PR's base branch
        `base` read before the attempt started."""
        value = {"start": start, "head": head, "base": base, "main": main, "failure": failure, "at": time.time()}
        with self._ci_main_merge_lock(pr) as name:
            self._atomic_write(name, json.dumps(value))

    @contextlib.contextmanager
    def _ci_main_merge_lock(self, pr: int):
        """The name of `pr`'s record, with the shared directory locked when the record lives there."""
        name = f"ci-main-merge-{pr}.json"
        with self._locked() if self.shares(name) else contextlib.nullcontext():
            yield name

    def _ci_main_merge(self, pr: int) -> dict:
        name = f"ci-main-merge-{pr}.json"
        try:
            value = json.loads((self._store(name) / name).read_text())
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def ci_main_merge_head(self, pr: int) -> str:
        """The head a fix-ci attempt produced by merging the base branch, or "" if none is recorded,
        the record names no failure, or that head was already found to fail differently."""
        value = self._ci_main_merge(pr)
        head, failure = value.get("head"), value.get("failure")
        if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head):
            return ""
        if not isinstance(failure, str) or not failure or value.get("declined") == head:
            return ""
        return head

    def ci_main_merge_failure(self, pr: int) -> str:
        """The `ci_failure_signature` the recorded attempt set out to repair, or ""."""
        failure = self._ci_main_merge(pr).get("failure")
        return failure if isinstance(failure, str) else ""

    def ci_main_merge_base(self, pr: int) -> str:
        """The base branch the recorded attempt merged and its head was built against, or ""."""
        base = self._ci_main_merge(pr).get("base")
        return base if isinstance(base, str) else ""

    def decline_ci_main_merge(self, pr: int, head: str) -> None:
        """`head` failed differently from the recorded failure: it is no longer evidence for closing."""
        with self._ci_main_merge_lock(pr) as name:
            value = self._ci_main_merge(pr)
            if value.get("head") == head:
                self._atomic_write(name, json.dumps({**value, "declined": head}))

    def clear_ci_main_merge(self, pr: int) -> None:
        """Forget the recorded head: a later fix-ci attempt started, so the recorded one was not the last."""
        with self._ci_main_merge_lock(pr) as name:
            (self._store(name) / name).unlink(missing_ok=True)

    def _rebase_progress(self, pr: int) -> dict | None:
        checkpoint = self._rebase_checkpoint(pr)
        return None if checkpoint is None else {"head": checkpoint["head"]}

    def _rebase_checkpoint(self, pr: int) -> dict | None:
        name = f"rebase-progress-{pr}.json"
        try:
            value = json.loads((self._store(name) / name).read_text())
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as error:
            raise RebaseBudgetUnavailable("rebase checkpoint is unreadable") from error
        if not isinstance(value, dict) or value.get("schema") != "tauceti-rebase-progress/v1":
            raise RebaseBudgetUnavailable("rebase checkpoint has an unsupported schema")
        checkpoint = value.get("checkpoint")
        if not isinstance(checkpoint, dict) or not isinstance(checkpoint.get("head"), str):
            raise RebaseBudgetUnavailable("rebase checkpoint has invalid evidence")
        at = checkpoint.get("build_status_at")
        if not checkpoint["head"] or (at is not None and (type(at) is not int or at <= 0)):
            raise RebaseBudgetUnavailable("rebase checkpoint has invalid evidence")
        return {"head": checkpoint["head"], "build_status_at": at}

    def rebase_budget_key(self, pr: int) -> str:
        checkpoint = self._rebase_progress(pr)
        if checkpoint is None:
            return f"rebase-pr-{pr}"
        proof = json.dumps(checkpoint, sort_keys=True, separators=(",", ":"))
        epoch = hashlib.sha256(proof.encode()).hexdigest()[:20]
        return f"rebase-pr-{pr}-{epoch}"

    def observe_rebase_progress(self, patch: PRInfo, *, handoff: bool) -> None:
        # A successful process, comment, push, unknown mergeability or ongoing
        # reconciliation request is insufficient. Reuse exact-head CI and
        # mergeability evidence already obtained by the ordinary survey.
        if (
            patch.is_draft
            or handoff
            or patch.mergeable != "MERGEABLE"
            or not patch.build_success
            or not patch.head_oid
            or {name.lower() for name in patch.labels}
            & {"needs-rebase", "keep", "hold", "wip", "human", "on-hold", "do-not-close"}
        ):
            return
        at = patch.build_status_at
        if at is not None and (type(at) is not int or at <= 0):
            return
        name = f"rebase-progress-{patch.number}.json"
        shared = self._store(name) is self.shared
        try:
            with self._locked() if shared else contextlib.nullcontext():
                stored = self._rebase_checkpoint(patch.number)
                if stored is not None and stored["head"] == patch.head_oid:
                    # The budget key names only the head, so recording its latest build time (a rerun
                    # can post a later one for the same head) keeps its budget and lets the time reject
                    # a delayed survey's older head.
                    if not shared or not self._rebase_checkpoint_is_newer(at, stored):
                        return
                elif stored is not None and shared and not self._rebase_checkpoint_is_newer(at, stored):
                    # Workers survey at different times, so a shared checkpoint moves only forward. A
                    # worker's own surveys are in order: any new healthy head renews its private budget.
                    return
                checkpoint = {"head": patch.head_oid, "build_status_at": at}
                self._atomic_write(name, json.dumps({"schema": "tauceti-rebase-progress/v1", "checkpoint": checkpoint}))
        except OSError:
            # If the checkpoint cannot be persisted, retain the existing budget.
            return

    @staticmethod
    def _rebase_checkpoint_is_newer(at: int | None, stored: dict) -> bool:
        """Whether a head whose build turned green at `at` supersedes the stored checkpoint. The times
        are the forge's own, so they order surveys made by any worker; an untimed head is unordered."""
        return at is not None and (stored["build_status_at"] is None or at > stored["build_status_at"])


# ============================================================================
# Survey — the shared read-only core. Classifies all open PRs per work-kind
# without acting. The picker, `status`, and the TUI all consume this one object.
# ============================================================================

BUILD_FAIL = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "STARTUP_FAILURE", "ACTION_REQUIRED"}

TARGET_MARKER_RE = re.compile(r"<!--tauceti-target:v1 (\{[^}]*\})-->")

TARGET_ID_RE = re.compile(r'"id"\s*:\s*"([^"]+)"')


def review_error_key(pr: int) -> str:
    """When this host's latest review error on `pr` happened (epoch seconds), for the retry back-off."""
    return f"review-err-{pr}-at"


def review_cap_close_key(pr: int) -> str:
    """When this host may next try to close `pr` at the review-error cap (a declined close waits)."""
    return f"review-cap-close-{pr}-retry-at"


def review_error_retry_at(counters, pr: int, errors: int) -> float:
    """The earliest time this host retries a review of `pr` after `errors` consecutive review errors.

    The first error waits REVIEW_ERROR_BACKOFF_S and each further one doubles the wait, so a PR whose
    review keeps failing is retried less and less often until it reaches MAX_REVIEW_ERRORS."""
    if errors <= 0:
        return 0.0
    return counters.read(review_error_key(pr)) + REVIEW_ERROR_BACKOFF_S * 2 ** min(errors - 1, 16)


def _review_error_state(counters, p, attempts: int, now: float) -> str:
    """`capped`, `backoff` or `ready` for a review candidate with `attempts` errors on this host."""
    if p.automatic_bump:
        return "ready"
    if attempts >= MAX_REVIEW_ERRORS:
        return "capped"
    return "backoff" if review_error_retry_at(counters, p.number, attempts) > now else "ready"


def _suppress_uncounted(kind, c, error) -> None:
    """Hold back a candidate whose attempts cannot be counted: its budget may be spent."""
    kind.suppressed.append(replace(c, reason=f"{c.reason}; {error}", budget=0, budget_unread=True))


def _file_review_candidate(sv, counters, p, c) -> None:
    """Offer a review candidate, or hold it back while its review errors back off or once they are capped."""
    state = _review_error_state(counters, p, c.attempts, time.time())
    if state == "ready":
        sv.reviewable.actionable.append(c)
        return
    if state == "capped":
        reason = f"review errored {c.attempts} times without completing a review"
        sv.review_capped.append(p.number)
        # The fleet's own PRs close at the cap (a model-free unit, dispatch -> _close_review_capped_pr);
        # anyone else's, or one outside TAUCETI_OWN_BRANCHES, just get no more review rounds from this host.
        if owns_pr(sv, p) and own_branch(p) and counters.read(review_cap_close_key(p.number)) <= time.time():
            sv.reviewable.actionable.append(replace(c, reason=reason, close_at_review_cap=True))
            return
    else:
        at = time.strftime("%H:%M", time.localtime(review_error_retry_at(counters, p.number, c.attempts)))
        reason = f"review errored {c.attempts} times; retrying after {at}"
    sv.reviewable.suppressed.append(replace(c, reason=reason))


def _unchanged_review_at(counters, pr: int, head: str, scope: str = "") -> float | None:
    """When this worker, or a peer on the host (`scope`), last found `head`'s verdict already
    published, or None. Either record means the engine has nothing new to say about the head itself;
    only a contest reply posted after it can, so callers look for one before skipping the PR."""
    times = []
    check = getattr(counters, "unchanged_review_recent", None)
    if check and check(pr, head):
        when = getattr(counters, "unchanged_review_at", None)
        at = when(pr, head) if when else None
        times.append(at if isinstance(at, (int, float)) else 0.0)
    if scope:
        at = peer_claims.unchanged_review_noted_at(scope, pr, head)
        if at is not None:
            times.append(at)
    return max(times) if times else None


def _unchanged_review_recent(counters, pr: int, head: str, scope: str = "") -> bool:
    return _unchanged_review_at(counters, pr, head, scope) is not None


def target_marker_focuses(body: str) -> tuple[str, ...]:
    """Concrete roadmap focuses in target markers; all/auto are scopes, not roadmap area names."""
    return tuple(target_focuses(body))


def work_target_keys(body):
    result = set()
    for match in TARGET_MARKER_RE.finditer(body):
        try:
            target = json.loads(match[1])
        except ValueError:
            continue
        if all(isinstance(target.get(key), str) and target[key] for key in ("focus", "id")):
            result.add(json.dumps([target["focus"], target["id"]], separators=(",", ":")))
    return tuple(sorted(result))


def origin_pr_url(body):
    match = re.search(r"^Origin-PR:\s*(https?://[^\s]+)\s*$", body, re.M | re.I)
    return match[1].rstrip("/") if match else ""


@dataclass(frozen=True)
class PRInfo:
    number: int
    head_oid: str
    head_ref: str
    head_owner: str
    head_repo: str
    is_draft: bool
    mergeable: str  # MERGEABLE | CONFLICTING | UNKNOWN
    author: str
    build_success: bool
    build_failed: bool
    author_is_bot: bool = False  # a GitHub App / bot author (e.g. the review bot's bump PRs)
    title: str = ""
    target_focuses: tuple[str, ...] = ()  # synchronous fallback while the derived roadmap label is pending
    labels: tuple[str, ...] = ()  # label names carried by the PR (the status pipeline + roadmap area)
    # When the authoritative `build` status was posted for THIS head (epoch seconds), i.e. the instant
    # the PR became reviewable — so "awaiting review since" is exactly this, and a new push resets it
    # with the head's new status. None when no `build` status carries a readable timestamp. Read off
    # the rollup we already fetch, so it costs no extra GitHub call.
    build_status_at: int | None = None
    # GitHub's own clock on the PR, carried so ReviewState can tell whether anything about it has
    # changed since it last read its comments (see ReviewState.observe). Free in the query we already
    # make; "" when unknown, which reads as "cannot tell" and falls back to the plain TTL.
    updated_at: str = ""
    bump_integration_failed: bool = False
    self_tested: bool = False
    # A failed `scope` status on this head. For a self-tested head, which skips PR CI, PR status
    # posts it when the diff fails PR CI's size guards; queue admission refuses that head too.
    scope_failed: bool = False
    # Every `build` status on this head is FAILURE. ERROR and the other BUILD_FAIL states may be
    # infrastructure, so only this is evidence for retiring a PR without a model call.
    build_failure_only: bool = False
    work_targets: tuple[str, ...] = ()
    origin_pr: str = ""

    @property
    def review_ready(self) -> bool:
        return self.build_success or (self.self_tested and not self.scope_failed)

    @property
    def review_ready_at(self) -> int | None:
        """When this head became reviewable, or None when unknown: when its `build` status was posted.

        A self-tested head skips PR CI and never gets that status, so its last update stands in: a push,
        label or comment restarts the clock, which can only understate the wait."""
        if self.build_status_at is None and self.self_tested:
            return _parse_iso8601(self.updated_at)
        return self.build_status_at

    @property
    def needs_ci_repair(self) -> bool:
        return self.build_failed and not self.self_tested

    @property
    def automatic_bump(self) -> bool:
        return (
            self.author_is_bot
            and f"{self.head_owner}/{self.head_repo}" == TAUCETI
            and self.head_ref.startswith(BUMP_HEAD_PREFIX)
        )

    @staticmethod
    def from_json(d: dict) -> PRInfo:
        rollup = d.get("statusCheckRollup") or []
        head_owner = (d.get("headRepositoryOwner") or {}).get("login", "")
        # The required `build` signal is a commit STATUS (a StatusContext with context=="build",
        # carrying `state`), posted by the trusted sandboxed-build workflow — that is exactly what
        # branch protection and the merge gate read. We read ONLY that status, never a check-run. A
        # check-run reflects a JOB's outcome, which can go red on a transient INFRA / status-report
        # hiccup while the authoritative `build` status is green — the false-red that once routed a
        # green PR to fix-ci and wedged it. (The sandboxed-build job used to be named `build`, so its
        # check-run collided with this status context; TauCeti#1156 renamed it to `sandboxed-build`, so
        # no check-run named `build` exists at all now.) A PR with no `build` status yet is pending —
        # neither success nor failed — and simply waits for the trusted build to post.
        from tauceti_tools.self_tested import accepted

        local = d.get("baseRefName", "main") == "main" and accepted(
            d.get("labels"),
            branch=d.get("headRefName", ""),
        )
        build_states = [c.get("state") for c in rollup if c.get("context") == "build"]
        # `gh` normalizes a StatusContext's createdAt to `startedAt`, so this is when the build status
        # was posted. With several `build` contexts the LATEST is when the head became fully green.
        posted = [_parse_iso8601(c.get("startedAt")) for c in rollup if c.get("context") == "build"]
        return PRInfo(
            number=d["number"],
            title=d.get("title", ""),
            target_focuses=tuple(d["target_focuses"])
            if "target_focuses" in d
            else target_marker_focuses(d.get("body", "")),
            head_oid=d.get("headRefOid", ""),
            head_ref=d.get("headRefName", ""),
            head_owner=head_owner,
            head_repo=(d.get("headRepository") or {}).get("name", ""),
            is_draft=bool(d.get("isDraft")),
            mergeable=d.get("mergeable", "UNKNOWN"),
            author=(d.get("author") or {}).get("login", ""),
            author_is_bot=bool((d.get("author") or {}).get("is_bot")),
            build_success=bool(build_states) and all(s == "SUCCESS" for s in build_states),
            build_failed=any(s in BUILD_FAIL for s in build_states),
            build_failure_only=bool(build_states) and all(s == "FAILURE" for s in build_states),
            labels=tuple((lb.get("name") or "") for lb in (d.get("labels") or [])),
            build_status_at=max([t for t in posted if t is not None], default=None),
            updated_at=str(d.get("updatedAt") or ""),
            self_tested=local,
            scope_failed=any(c.get("context") == "scope" and c.get("state") in BUILD_FAIL for c in rollup),
            work_targets=work_target_keys(d.get("body", "")),
            origin_pr=origin_pr_url(d.get("body", "")),
            bump_integration_failed=any(
                c.get("context") == "bump-integration" and c.get("state") in BUILD_FAIL for c in rollup
            ),
        )


@dataclass
class Candidate:
    pr: int
    head: str
    reason: str = ""
    attempts: int = 0
    budget: int = 0
    contest: str = ""  # set to the contested rubric when this is an author-contest re-review
    contest_reply_id: int = 0  # the review-comment id of the contesting reply (the 👀 claim anchor)
    ready_at: int | None = None  # when this exact review unit became actionable
    preferred_reviewer: str = ""  # latest scoreboard publisher; gets a short first refusal
    rebase_budget_key: str = ""  # immutable budget chosen by this survey, including its verified progress epoch
    rebase_handoff: bool = False  # a requested integration repair: its per-PR budget is never renewed
    budget_unread: bool = False  # attempts set to the cap only because the stored count could not be read
    foreign_repair_base: str = ""  # explicit one-PR operator scope; never adds the fork to other stages
    import_repair: bool = False  # keep ordinary CI on every publication from the import-only route
    live_conflict: bool = False  # set only by dispatch's fresh check of the selected head
    bump_integration_failure: bool = False
    bump_pending: bool = False  # an automatic bump taken before its build finished
    automatic_bump: bool = False  # the review bot's own bump PR, whose red head has unlimited rounds
    final_resolution: bool = False  # existing own-PR fix, rebase or fix-ci budget is spent; resolve or close
    close_at_review_cap: bool = False  # an owned PR whose review errored MAX_REVIEW_ERRORS times: close it
    partial_history: bool = False  # selected from PR facts; the agent/engine investigates missing history
    rereview: bool = False  # a review of a PR already reviewed at an earlier head: closest to approval
    # Any other review on a native forge (Forgejo), whoever authored the PR: a first review, or a
    # retry at a head whose review errored. Offered with the re-reviews: behind the fixes, which
    # never run out on Forgejo, these PRs were never offered at all.
    native_review: bool = False
    # A review of a PR carrying one of the operator's priority labels (TAUCETI_PRIORITY_LABELS): offered
    # with the automatic bumps, ahead of every other PR work. Reviews only; repairs keep their order.
    priority: bool = False
    source_repository: RepositoryRef | None = None
    source_repository_id: int | None = None
    progress: dict | None = field(
        default=None, repr=False, compare=False
    )  # current claimed-PR baseline; never persisted
    # A roadmap round's finding that its item is already in the library (credit_findings.Finding).
    credit_finding: object | None = field(default=None, repr=False, compare=False)
    # The checkout's HEAD once this round had prepared it, before its agent started.
    round_base: str | None = field(default=None, repr=False, compare=False)


@dataclass
class WorkKind:
    name: str
    actionable: list[Candidate] = field(default_factory=list)
    suppressed: list[Candidate] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.actionable)


@dataclass
class Survey:
    worker_id: str
    open_prs: list[PRInfo] = field(default_factory=list)
    n_open_nondraft: int = 0
    n_reviewable: int = 0
    # Open non-draft PRs bucketed by the STATUS_LABELS pipeline, in that fixed order: (label, total,
    # mine) where `mine` is the subset authored by the worker's own GitHub identity. Drives the
    # per-round "open PRs" line; a zero bucket is still listed so the columns line up round to round.
    status_labels: list[tuple[str, int, int]] = field(default_factory=list)
    # Open non-draft PRs carrying NONE of the STATUS_LABELS — normally zero (CI keeps every PR
    # labelled). Surfaced on the line only when nonzero, so a stalled labeller (which would otherwise
    # drain every bucket to zero and read as "no open PRs") shows up instead of vanishing.
    n_status_unlabeled: int = 0
    rebaseable: WorkKind = field(default_factory=lambda: WorkKind("rebase"))
    reviewable: WorkKind = field(default_factory=lambda: WorkKind("review"))
    needs_fix: WorkKind = field(default_factory=lambda: WorkKind("fix"))
    red_ci: WorkKind = field(default_factory=lambda: WorkKind("fix-ci"))
    bump: WorkKind = field(default_factory=lambda: WorkKind("bump"))  # broken bump-mathlib PRs
    lint_repair: WorkKind = field(default_factory=lambda: WorkKind("lint-repair"))  # full-lint repair PRs
    progress: WorkKind = field(default_factory=lambda: WorkKind("progress"))  # a roadmap report is due
    audit: WorkKind = field(default_factory=lambda: WorkKind("audit"))  # a section audit may run
    overlap_scan: WorkKind = field(default_factory=lambda: WorkKind("overlap-scan"))
    overlap_fix: WorkKind = field(default_factory=lambda: WorkKind("overlap-fix"))
    me_login: str = ""
    roadmap_only: str = ""
    roadmap_skip: list[str] = field(default_factory=list)
    # This is deliberately scoped by roadmap_only/roadmap_skip: authoring backpressure in a focused
    # run is the number of our open, non-draft roadmap PRs that belong to that run's selected areas,
    # not the number of every PR we have open across the project.
    n_mine_open: int = 0
    roadmap_backpressure: bool = False
    max_open_prs: int = field(default_factory=configured_max_open_prs)
    next_auto_stage: str | None = None
    github_failed: bool = False
    # Structured shared-state outage (github_state.last_failure()): unknown coverage, not an empty inventory.
    dependency_wait: dict | None = None
    discovery_gaps: int = 0  # diagnostic only; partial history never stops work selection
    discovery_gap_prs: list[int] = field(default_factory=list)
    # A native source survey's review-index refresh reads, and the PRs it could not refresh (lock wait
    # expired or the source failed), which this survey leaves unclassified. Diagnostic.
    detail_reads: int = 0
    detail_deferred: int = 0
    errors: list[str] = field(default_factory=list)
    # PRs whose review has ERRORED (engine can't post a verdict) MAX_REVIEW_ERRORS times on this host.
    # CI's round cap can't catch them (rounds never advance), so the round closes the ones the fleet
    # maintains and offers no further reviews of the rest (work_units._close_review_capped).
    review_capped: list[int] = field(default_factory=list)
    # Tended PRs that are NOT actionable for `fix`, each with a one-line reason (awaiting first review,
    # head moved since review, reviews all green, fix attempts spent, or a transient fetch failure). A
    # fix-focused worker logs these so it explains its idleness instead of sitting on a bare "no eligible
    # work" — reviews are async, so a one-shot `work --only fix` right after opening a PR commonly finds
    # the scoreboard not yet posted. (pr, reason) for a one-line status note.
    fix_waiting: list[tuple[int, str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        # Retained only so the TUI's live roadmap dials can rescope without another GitHub fetch.
        # This is intentionally not a dataclass field: `status --json` uses asdict() and should not
        # duplicate the worker's PRs in its public payload.
        self._mine_open_prs: list[PRInfo] = []
        # pr -> why the (undocumented) review throttles removed it from THIS round's queue. Also not a
        # dataclass field, and for a second reason beyond the payload: it is a property of one round's
        # options, not of the survey, so `status` and the dashboard must never report it. It exists so
        # a `--pr` round can explain a target the throttles took, instead of reporting the survey found
        # it no work.
        self._review_throttled: dict[int, str] = {}
        # The umbrella round (docs/umbrellas.md) when roadmap_only names an umbrella; not a field, so
        # `status --json` keeps its shape. Read it through `umbrella`.
        self._umbrella = None
        # The account's open roadmap PRs on the project's other forges (account_pressure), added to
        # this survey's own count; None for a forge whose count is unknown, which blocks authoring.
        self._account_others: dict[str, int | None] = {}
        self._own_open = 0

    @property
    def umbrella(self):
        """The umbrella round this survey's roadmap_only names, or None. A dashboard dial that moves
        roadmap_only elsewhere drops it until the next survey."""
        umbrella = self._umbrella
        return umbrella if umbrella is not None and umbrella.umbrella.name == self.roadmap_only else None

    def covers(self, pr: PRInfo) -> bool:
        """Whether a PR is in this survey's roadmap scope. An umbrella covers a PR in any of its member
        areas outside --roadmap-skip; PRs with no roadmap area stay in every scope, as in_scope keeps them."""
        umbrella = self.umbrella
        if umbrella is None:
            return in_scope(pr.labels, pr.target_focuses, pr.head_ref, self.roadmap_only, self.roadmap_skip)
        areas = roadmap_focuses(pr.labels, pr.target_focuses, pr.head_ref)
        return not areas or bool(areas & {label_key(area) for area in umbrella.scope})

    def owns(self, pr: PRInfo) -> bool:
        # Qualified source records cannot fall back to a GitHub display login.
        return not hasattr(pr, "source_repository") and pr.author == self.me_login

    def authored(self, pr: PRInfo) -> bool:
        """PRs this identity opened itself: authoring pressure and "mine" counts use these."""
        return self.owns(pr)

    def kind(self, name: str) -> WorkKind:
        return {
            "rebase": self.rebaseable,
            "review": self.reviewable,
            "fix": self.needs_fix,
            "fix-ci": self.red_ci,
            "bump": self.bump,
            "lint-repair": self.lint_repair,
            "progress": self.progress,
            "audit": self.audit,
            "overlap-scan": self.overlap_scan,
            "overlap-fix": self.overlap_fix,
        }[name]

    def rescope_roadmap(self) -> None:
        """Recompute authoring pressure after roadmap-only/skip changes, including live TUI dials."""
        automatic = getattr(self, "_automatic_open_count", None)
        umbrella = self.umbrella
        if umbrella is not None:
            # The skip dial may have taken members out of the umbrella or brought them back.
            self._umbrella = umbrella = umbrella.rescoped(self.roadmap_skip)
        self._own_open = (
            automatic
            if automatic is not None
            else roadmap_open_count(
                self._mine_open_prs,
                self.roadmap_only,
                self.roadmap_skip,
                within=None if umbrella is None else umbrella.scope,
            )
        )
        others = self._account_others.values()
        self.n_mine_open = self._own_open + sum(count for count in others if count is not None)
        # An unknown count on another forge fails closed: the account may already be at its limit.
        self.roadmap_backpressure = self.n_mine_open >= self.max_open_prs or None in others
        self.next_auto_stage = _next_auto_stage(self)

    @property
    def own_open(self) -> int:
        """This survey's own forge's share of n_mine_open."""
        return self._own_open

    @property
    def open_count_complete(self) -> bool:
        """Whether n_mine_open counts every project forge; an unknown count blocks authoring. A
        failed survey's count is unknown."""
        return not self.github_failed and None not in self._account_others.values()

    @property
    def open_totals_complete(self) -> bool:
        """Whether n_open_nondraft and the status-label totals count every surveyed forge's
        current listing; `_stale_totals` names the forges whose fallback listing they leave out."""
        return not getattr(self, "_stale_totals", ())

    def count_account(self, others: dict[str, int | None]) -> None:
        """Judge authoring against the account's open PRs on every forge: `others` maps each other
        project forge to its count there, or None when that count is unavailable."""
        self._account_others = dict(others)
        self.rescope_roadmap()

    def status_label_line(self) -> str:
        """One-line breakdown of open non-draft PRs by status label: 'N label (M mine), N label (M),
        ...'. Each entry pairs the total carrying that label with the subset the worker itself authored;
        the first entry spells out 'mine' so the trailing parenthesized numbers read unambiguously. A
        PR may carry several status labels (counted in each), so the totals need not sum to the PR
        count; a nonzero unlabeled tail flags PRs the labeller missed."""
        parts = []
        for i, (label, total, mine) in enumerate(self.status_labels):
            parts.append(f"{total} {label} ({mine} mine)" if i == 0 else f"{total} {label} ({mine})")
        if self.n_status_unlabeled:
            parts.append(f"{self.n_status_unlabeled} unlabeled")
        return ", ".join(parts)


def owns_pr(survey, pr: PRInfo, *, casefold_legacy=False) -> bool:
    qualified = hasattr(pr, "source_repository") or hasattr(survey, "source_repository")
    if casefold_legacy and not qualified:
        author, login = getattr(pr, "author", ""), getattr(survey, "me_login", "")
        return bool(author and login and author.casefold() == login.casefold())
    if owns := getattr(survey, "owns", None):
        return owns(pr)
    return not qualified and pr.author == survey.me_login


def owns_author(survey, author: dict | None) -> bool:
    """Fresh projected author check; source identity never falls back to login."""
    if hasattr(survey, "source_repository"):
        check = getattr(survey, "owns_author", None)
        return bool(check and check(author))
    login = author.get("login") if isinstance(author, dict) else None
    me_login = getattr(survey, "me_login", "")
    return bool(isinstance(login, str) and login and me_login and login.casefold() == me_login.casefold())


def bucket_status_labels(nondraft: list[PRInfo], me_login: str, *, owns=None) -> tuple[list[tuple[str, int, int]], int]:
    """Bucket open non-draft PRs by the STATUS_LABELS pipeline (fixed order). Returns
    (buckets, unlabeled) where each bucket is (label, total, mine) — total carrying that label, and the
    subset authored by `me_login` — and `unlabeled` counts PRs with none of the status labels. A PR
    with several status labels is counted in each bucket, so the totals need not partition the PRs.
    Shared by survey() and its test so there is one bucketing rule, not two."""
    buckets = [
        (
            label,
            sum(1 for p in nondraft if label in p.labels),
            sum(
                1
                for p in nondraft
                if label in p.labels
                and (owns(p) if owns else not hasattr(p, "source_repository") and p.author == me_login)
            ),
        )
        for label in STATUS_LABELS
    ]
    unlabeled = sum(1 for p in nondraft if not any(label in p.labels for label in STATUS_LABELS))
    return buckets, unlabeled


def roadmap_open_count(prs: list[PRInfo], only: str, skip: list[str], within=None) -> int:
    """Count open roadmap PRs in the current authoring scope.

    ``only`` is the survey's normalized value: a concrete area, ``auto`` (a random eligible area
    will be selected later), or ``any`` (all eligible areas). For a concrete area, only its exact
    ``roadmap/<area>`` focus counts and --roadmap-only wins over an overlapping skip. Derived area
    labels are authoritative when present; a concrete synchronous target-marker focus
    is the fallback during label lag. ``roadmap/none`` is not roadmap work, while an Unknown label
    or an unresolved ``roadmap/`` branch counts in every scope so the safety limit cannot fail open.
    A PR is counted once. ``within``, for an umbrella (docs/umbrellas.md), is its member areas
    outside the skip list: a PR in any of them counts, and ``only`` (the umbrella's name) does not.
    Focuses are label keys, which shorten a name too long for a GitHub label, so every area name
    here is compared through ``label_key``.
    """

    def focuses(p: PRInfo):
        return roadmap_focuses(p.labels, p.target_focuses, p.head_ref)

    if within is not None:
        within = {label_key(area) for area in set(within) - set(skip)}
        return sum((areas := focuses(p)) is None or bool(areas & within) for p in prs)

    if only not in ("", "any", "auto"):
        key = label_key(only)
        return sum((areas := focuses(p)) is None or key in areas for p in prs)

    skipped = {label_key(area) for area in skip}
    return sum((areas := focuses(p)) is None or bool(areas - skipped) for p in prs)


def spread_candidates(candidates: list, rng=random) -> list:
    """Shuffle candidates so concurrent workers spread their first picks.

    The review engine's Git lease and authoring branch claims decide contention.
    Returns a new list; independent worker processes use independent RNG state.
    """
    out = list(candidates)
    rng.shuffle(out)
    return out


def _review_age_weight(candidate: Candidate, now: float) -> float:
    """Linear aging with a one-day cap; unknown/future timestamps stay at the base weight."""
    waited = max(0.0, now - candidate.ready_at) if candidate.ready_at is not None else 0.0
    return 1.0 + min(waited, REVIEW_AGE_CAP_S) / REVIEW_AGE_SCALE_S


def _scoreboard_reviewer(meta: Meta) -> str:
    value = meta.data.get("submitted_by")
    return value if isinstance(value, str) else ""


def prioritize_review_candidates(
    candidates: list[Candidate], reviewer: str, *, now: float | None = None, rng=random
) -> tuple[list[Candidate], list[Candidate]]:
    """Apply soft reviewer affinity, then return an age-weighted random permutation.

    During the grace period a prior publisher's units form that reviewer's first tier and are hidden
    from peers. Expired or unowned units form the shared tier. Missing identity/timestamps fail open.
    The second return value is the foreign-affinity set deferred for this worker.
    """
    stamp = time.time() if now is None else now
    login = (reviewer or "").casefold()
    owned: list[Candidate] = []
    shared: list[Candidate] = []
    deferred: list[Candidate] = []
    for candidate in candidates:
        owner = (candidate.preferred_reviewer or "").strip()
        waited = max(0.0, stamp - candidate.ready_at) if candidate.ready_at is not None else None
        in_grace = bool(owner and login and waited is not None and waited < REVIEW_AFFINITY_GRACE_S)
        if not in_grace:
            shared.append(candidate)
        elif owner.casefold() == login:
            owned.append(candidate)
        else:
            deferred.append(candidate)

    def weighted(items: list[Candidate]) -> list[Candidate]:
        # Exponential keys produce a weighted permutation without replacement. random() may legally
        # return zero, so clamp it away from log(0) without changing any ordinary RNG result.
        keyed = []
        for candidate in items:
            draw = max(float(rng.random()), 1e-300)
            keyed.append((-math.log(draw) / _review_age_weight(candidate, stamp), candidate))
        keyed.sort(key=lambda item: item[0])
        return [candidate for _, candidate in keyed]

    return weighted(owned) + weighted(shared), deferred


def fix_disposition(
    meta: Meta,
    head: str,
    build_success: bool,
    blocking: bool,
    per_head: int,
    *,
    pending_contest: bool = False,
    unlimited: bool = False,
) -> tuple[str, str]:
    """Classify a tended PR for the `fix` stage from its scoreboard meta. Returns (disposition, reason):

      'actionable' — a blocking rubric stands at the current head, under the per-head attempt budget
      'exhausted'  — blocking at head, but the per-head fixer budget is spent (reason names the count)
      'waiting'    — not actionable now; reason explains why (awaiting first review, head moved,
                     reviews all green, or a transient fetch failure) so a fix-focused worker can say
                     whether to wait for reviews, re-push, or stop
      'skip'       — nothing worth a status line (a red PR awaiting CI, not review)

    `blocking` is rs.ledger_blocking(pr, head) — the same authority CI's close reads — passed in so this
    stays a pure formatter with no second copy of the blocking rule. A pure function (no I/O): the survey
    fetches the meta + predicate, this decides the disposition and phrases the reason.
    """
    lh = str(meta.data.get("head_sha") or "")
    if lh != head and not build_success:
        return ("skip", "")  # red build: fix-ci/bump greens it before a review can land — not fix's
    # A failed live fetch — whether or not a stale cache backs it — means we can't trust head_sha to
    # tell "head moved" from "couldn't refresh", so don't assert either; say so and let a later round
    # retry. This check used to sit inside the head-moved branch alone, which left the more dangerous
    # case uncovered: a stale scoreboard whose head HAPPENS to match the current one sailed straight
    # through to 'actionable' and scheduled a fixer off review state nobody had been able to confirm.
    # `assumed` is deliberately not refused here. It is the normal state of a warm cache, and refusing
    # it would park every fix candidate until the backstop expired; what protects the spend is that
    # dispatch() re-reads this PR live before acting on it.
    if meta.provenance in ("fetch_failed", "stale"):
        return ("waiting", "could not read current review state (GitHub fetch failed) — will retry next round")
    if lh != head:
        # No (current) review verdict stands at the head.
        if lh:
            return ("waiting", f"reviewed at {lh[:12]}; head moved to {head[:12]} — awaiting re-review")
        return ("waiting", "build-green, awaiting first review (no scoreboard at this head yet)")
    if not blocking:
        # head matches the scoreboard. With verdicts present this is a genuine all-green; with none at all
        # (a malformed/skeleton scoreboard) ledger_blocking is also false, but "all green" would mislead.
        if (meta.data.get("states") or {}) or (meta.data.get("runs") or []):
            return ("waiting", "reviews all green — nothing to fix")
        return ("waiting", "review recorded at this head but no rubric verdicts yet — awaiting review")
    if pending_contest:
        # A fix round may legitimately answer a wrong finding by contesting it without pushing. Until
        # review adjudicates that reply, the durable scoreboard remains blocking at the same head;
        # scheduling another fixer would only burn the per-head budget on the identical finding.
        return ("waiting", "author contest awaiting re-review")
    if not unlimited and per_head >= MAX_FIX_ATTEMPTS:
        return (
            "exhausted",
            f"blocking review at head, but fix attempts are spent ({per_head}/{MAX_FIX_ATTEMPTS}) — resolve or close the authored PR",
        )
    return ("actionable", "")


def progress_argv(state: Path, *args: str) -> list[str]:
    """The TauCetiProgress CLI, cached separately for each immutable source revision.

    uv's shared ``uvx`` tool environment is keyed by the unchanged package name/version rather than
    reliably by the Git revision passed through ``--from``. Reusing it after a pin bump can therefore
    execute an older checkout. A per-ref cache preserves normal reuse within a release while making
    the revision part of the cache identity.
    """
    cache = state / "cache" / "uvx" / "tauceti-progress" / PROGRESS_REF
    return [
        "uvx",
        "--cache-dir",
        str(cache),
        "--from",
        f"git+https://github.com/{PROGRESS}@{PROGRESS_REF}",
        "tauceti-progress",
        *args,
    ]


def progress_flags_reason() -> str:
    return (
        f"{PROGRESS} at {PROGRESS_REF[:12]} rejected the `plan` flags that progress_strategy and "
        "progress_skip add; set TAUCETI_PROGRESS_REF to a revision that has them, or unset both "
        f"settings (not retried on this revision; clear state/{PROGRESS_FLAGS_KEY} to retry)"
    )


def progress_poll_wait(cfg: Config, counters: Counters, delay: float, reason: str) -> None:
    """Under the threshold strategy, hold the next plan for `delay` seconds and keep why for the survey."""
    counters.write("progress-poll-at", int(time.time() + delay))
    try:
        cache = cfg.state / "cache" / "progress-poll.json"
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"reason": reason}))
    except OSError:
        pass


def progress_due(cfg: Config, counters: Counters) -> tuple[bool, str]:
    """Is a roadmap progress report due? `(due, reason)`.

    Cost discipline matters here, because this runs on EVERY round and every ~90s behind the
    dashboard, whereas a report is wanted about every eight hours. So this is the cheap half of the
    decision: one `gh api` call for the roadmap repo's recent commit subjects, no clone, no PR query
    — and the VERDICT is cached (not the raw response), so it is not re-derived while a round is in
    flight. The expensive half (the roadmap checkout, the per-area label queries, the model) happens
    in the round.

    Never raises. The cascade is first-actionable-wins and a stage that raises aborts the whole round,
    so a broken `uvx`, a GitHub hiccup or a bad exit here must read as "not due" and let the round fall
    through to review and fix work. A stage that can throw is a stage that can wedge the worker.
    """
    from .progress_publication import retained

    prepared = retained(cfg)
    if prepared:
        from .github_outbox import actor

        try:
            selected = actor(dict(os.environ))
        except Exception:
            selected = None
        if not selected:
            return False, "prepared progress waiting for authenticated actor"
        if prepared["actor"] != selected:
            return False, "prepared progress belongs to another GitHub actor"
        if prepared.get("retry_at", 0) > time.time():
            if prepared.get("place"):
                return False, "prepared progress report waiting for a place under progress_max_open"
            return False, "prepared progress publication waiting for reconciliation"
        return True, "prepared progress report ready to resume publication"
    if (cfg.state / "progress/work/publication.json").exists():
        return False, "prepared progress receipt needs recovery; files preserved"
    threshold = progress_strategy() == "threshold"
    if (threshold or progress_skip()) and counters.read(PROGRESS_FLAGS_KEY):
        return False, progress_flags_reason()
    if (retry_at := counters.read("progress-docs-retry-at")) > time.time():
        when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(retry_at))
        return (
            False,
            f"waiting-documentation: mechanical preparation will retry after {when}; stage diagnostics retained",
        )
    if counters.read("progress-mechanical-retry-at") > time.time():
        return False, "progress mechanical work is cooling down; prose cadence remains unspent"
    cache = cfg.state / "cache" / "progress-due.json"
    try:
        if not threshold and cache.exists() and (time.time() - cache.stat().st_mtime) < PROGRESS_TTL:
            d = json.loads(cache.read_text())
            return bool(d.get("due")), str(d.get("reason") or "")
    except (OSError, ValueError):
        pass

    # A durable attempt breaker, independent of whether a report ever LANDS. The cadence check keys on
    # the last merged report, so a stuck or rejected PR would otherwise leave it true for ever and
    # every round would burn on it.
    last_attempt = counters.read("progress-attempt-ts")
    if last_attempt and (time.time() - last_attempt) < PROGRESS_ATTEMPT_GAP:
        gap_h = (time.time() - last_attempt) / 3600.0
        return False, f"a progress round was attempted {gap_h:.1f}h ago; waiting out the attempt gap"
    if counters.read(PROGRESS_ERROR_KEY) >= MAX_PROGRESS_ERRORS:
        return False, (
            f"progress rounds have failed {counters.read(PROGRESS_ERROR_KEY)}x; "
            f"backing off (clear state/{PROGRESS_ERROR_KEY} to retry)"
        )

    if threshold:
        # No `due` here: the strategy has no project-wide cadence to ask about. The round's `plan` is
        # the poll, and the round sets when the next one is worth making (progress_poll_wait).
        if (poll_at := counters.read("progress-poll-at")) > time.time():
            try:
                reason = str(json.loads((cfg.state / "cache" / "progress-poll.json").read_text())["reason"])
            except (OSError, ValueError, KeyError, TypeError):
                reason = "no roadmap qualified at the last threshold plan"
            return False, f"{reason}; next plan after {time.strftime('%H:%M UTC', time.gmtime(poll_at))}"
        return True, "threshold plan: looking for a roadmap to report on"

    try:
        proc = subprocess.run(progress_argv(cfg.state, "due"), capture_output=True, text=True, timeout=300)
        # The verdict is on stdout. stderr carries uvx's build chatter ("Updating ...", "Building
        # ..."), which is not part of the reason and would otherwise fill the dashboard cell.
        out = (proc.stdout or "").strip().splitlines()
        verdict = out[-1].strip() if out else ""
        if proc.returncode == 0:
            due, reason = True, verdict or "due"
        elif proc.returncode == EX_NOPROGRESS:
            due, reason = False, verdict or "not due"
        else:
            err = (proc.stderr or "").strip().splitlines()
            detail = verdict or (err[-1].strip() if err else "")
            due, reason = False, f"progress due-check failed (rc={proc.returncode}): {detail[:200]}"
    except (OSError, subprocess.SubprocessError) as exc:
        due, reason = False, f"progress due-check could not run: {exc}"

    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"due": due, "reason": reason}))
    except OSError:
        pass
    return due, reason


def describe_dependency_wait(failure: dict) -> str:
    """One bounded line naming a dependency outage's concrete cause."""
    reason = failure.get("reason", "transport")
    detail = failure.get("detail")
    text = f"{failure.get('dependency', 'github-state')}: {reason}" + (f" ({detail})" if detail else "")
    if failure.get("circuit") == "open":
        text += "; circuit open"
    return text


def bust_progress_cache(cfg: Config) -> None:
    """Drop the cached `due` verdict so the next survey re-derives it.

    Called the moment a report is opened: without it this same worker would still read `due` from
    cache on its next round, minutes later, and open a second report before the first one merged.
    """
    try:
        (cfg.state / "cache" / "progress-due.json").unlink(missing_ok=True)
    except OSError:
        pass


def _umbrella_reader(read_survey, umbrella):
    """A github_state.read_survey for an umbrella (docs/umbrellas.md): one scoped read per member area
    in scope, merged by PR. The service is asked exactly what one worker pinned to each member asks,
    so an umbrella creates no history demand outside its areas. Unavailable if any read is, or when
    --roadmap-skip leaves no member, so the survey keeps its direct-inventory fallback."""

    def read(repo, _roadmap, skip, **kwargs):
        from .github_state import SurveyRows

        if not umbrella.scope:
            return False, None
        rows, counts, cached = {}, None, False
        for area in sorted(umbrella.scope):
            available, part = read_survey(repo, area, skip, **kwargs)
            if not available:
                return False, None
            for row in part:
                rows.setdefault(row["pr"]["number"], row)
            counts = getattr(part, "author_counts", None) if counts is None else counts
            cached = cached or getattr(part, "cached", False)
        return True, SurveyRows(list(rows.values()), counts, cached=cached)

    return read


def _report_progress(progress, stage: str) -> None:
    if progress is not None:
        progress(stage)


def survey(
    cfg: Config,
    gh: GitHub,
    rs: ReviewState,
    counters: Counters,
    *,
    deep: bool = True,
    stages=None,
    selected_roadmap=None,
    numbers=(),
    count_all_roadmaps=False,
    cached_only=False,
    umbrella=None,
    progress=None,
) -> Survey:
    """Classify relevant open PRs per enabled work-kind, without writes or model work.

    Local cache and verified rebase-progress checkpoints may be updated.

    `deep=False` skips the per-PR scoreboard reads (faster, coarse) for a quick glance; the picker
    always uses deep=True. `umbrella` is the umbrella round (docs/umbrellas.md) the selected roadmap
    names, whose member areas form the scope.
    """
    began = time.monotonic()
    _f = selected_roadmap if selected_roadmap is not None else roadmap_only()
    enabled = set(AUTO_STAGES if stages is None else stages)
    # Automatic rounds discover existing work across all areas. Explicit scopes
    # still filter before history reads; authoring chooses its area after maintenance.
    sv = Survey(
        worker_id=cfg.wid,
        roadmap_only=("auto" if _f is None else (_f or "any")),
        roadmap_skip=roadmap_skip(),
    )
    sv._umbrella = umbrella
    if getattr(gh, "direct_source", False) is True:
        from .source_survey import inventory_survey, worker_survey

        consumer = worker_survey if getattr(gh, "worker_capable", False) is True else inventory_survey
        runtime = {"rs": rs, "counters": counters, "progress": progress} if consumer is worker_survey else {}
        return consumer(
            cfg,
            gh,
            roadmap=sv.roadmap_only,
            skip=sv.roadmap_skip,
            deep=deep,
            stages=enabled,
            numbers=numbers,
            count_all_roadmaps=count_all_roadmaps,
            umbrella=umbrella,
            **runtime,
        )
    compact = []
    if seed := getattr(rs, "seed_survey", None):
        seed()
    try:
        _report_progress(progress, "surveying open PRs")
        from .github_state import read_survey

        if sv.umbrella is not None:
            # The service scopes by one area: read each member as a worker pinned there would.
            read_survey = _umbrella_reader(read_survey, sv.umbrella)
        available, compact = (
            read_survey(
                gh.repo,
                sv.roadmap_only,
                sv.roadmap_skip,
                numbers=numbers,
                stages=sorted(enabled),
                allow_cached=cached_only,
            )
            if deep and hasattr(gh, "repo")
            else (False, [])
        )
        if cached_only and not available:
            from .github_state import DEPENDENCY, last_failure

            failure = last_failure() or {"dependency": DEPENDENCY, "reason": "transport", "detail": ""}
            log(
                "Shared-state snapshot unavailable and no matching local snapshot; "
                "using the ordinary shared GitHub inventory cache without fetching per-PR histories "
                f"({describe_dependency_wait(failure)})"
            )
        elif getattr(compact, "cached", False):
            log("Shared-state refresh unavailable; selecting maintenance from the last complete local snapshot")
        raw = [row["pr"] for row in compact] if available else gh.open_prs()
        if available and seed:
            seed(compact)
    except StateQueryError as e:
        if not cached_only:
            raise
        # A malformed service URL is configuration for an operator, not an outage to wait out.
        sv.github_failed = True
        sv.dependency_wait = {
            "dependency": "github-state",
            "reason": "client_auth_configuration",
            "detail": str(e)[:200],
            "actionable": True,
        }
        sv.errors.append(f"global maintenance cache unavailable ({describe_dependency_wait(sv.dependency_wait)})")
        return sv
    except GitHubError as e:
        sv.github_failed = True
        sv.errors.append(str(e))
        return sv
    prs = [PRInfo.from_json(d) for d in raw]
    own = own_branches()
    if count_all_roadmaps:
        # The compact survey's per-author totals carry no branch names, so a branch scope counts
        # from the open-PR listing.
        totals = getattr(compact, "author_counts", None)
        counts = None if own else totals
        all_prs = prs if not available else []
        if available and counts is None:
            try:
                all_prs = [PRInfo.from_json(d) for d in gh.open_prs()]
            except GitHubError as e:
                if not own:
                    raise
                # The login's unscoped total bounds the scoped count; with neither, author nothing.
                counts = {me(): totals.get(me(), 0) if totals is not None else sv.max_open_prs}
                log(f"Open-PR listing unavailable; bounding the branch-scoped authoring count ({e})")
        sv._automatic_open_count = (
            counts.get(me(), 0)
            if counts is not None
            else roadmap_open_count(
                [p for p in all_prs if not p.is_draft and p.author == me() and own_branch(p)], "auto", sv.roadmap_skip
            )
        )
    if deep:
        prs = [p for p in prs if (p.number in numbers if numbers else sv.covers(p))]
    sv.open_prs = prs
    # Hand ReviewState this pass's clocks BEFORE any per-PR read below: they are what let it skip the
    # comment fetch for a PR that has not moved since the last round looked at it. A shallow survey
    # reads no review state at all and its callers need not supply one.
    if rs is not None:
        rs.observe(prs)
    classify_survey(
        cfg,
        gh,
        rs,
        counters,
        sv,
        enabled=enabled,
        deep=deep,
        compact=compact,
        cached_only=cached_only,
        allow_queue_owned=bool(numbers),
        progress=progress,
    )
    if deep:
        from .github_transport import event

        event(
            {
                "kind": "survey_result",
                "source": "compact" if available else "direct",
                "roadmap": sv.roadmap_only,
                "prs": len(prs),
                "inventory_prs": len(raw),
                "elapsed_ms": round((time.monotonic() - began) * 1000),
                "issue_gaps": sum(not row["review"]["issue_complete"] for row in compact or []),
                "review_gaps": sum(not row["review"]["review_complete"] for row in compact or []),
            }
        )
    return sv


def own_branch(pr: PRInfo) -> bool:
    """Whether `TAUCETI_OWN_BRANCHES` leaves this PR's head branch to this worker's maintenance."""
    own = own_branches()
    return own is None or own.search(pr.head_ref) is not None


def classify_survey(
    cfg,
    gh,
    rs,
    counters,
    sv,
    *,
    enabled,
    deep=True,
    compact=(),
    cached_only=False,
    review_without_ci=False,
    supports_external_repair=True,
    pending=None,
    allow_queue_owned=False,
    progress=None,
):
    """One scheduling policy over normalized inventory and source capabilities.

    Review admission can precede execution evidence on an explicitly configured
    source; this never sets build_success or grants queue/CI authority.
    """
    from .review_runtime import pending_reviews

    enabled = set(enabled)
    source = incidents.source_of(gh)
    pending = (pending_reviews(cfg) if deep else set()) if pending is None else pending
    prs = sv.open_prs

    def review_ready(pr):
        return pr.review_ready or review_without_ci

    nondraft = [
        p
        for p in prs
        if not p.is_draft
        and not (
            p.automatic_bump
            and {label.lower() for label in p.labels} & {"keep", "hold", "wip", "human", "on-hold", "do-not-close"}
        )
    ]
    me_login = sv.me_login or me()
    sv.me_login = me_login
    maintained = [p for p in nondraft if own_branch(p)]
    mine = [p for p in maintained if sv.authored(p)]
    # Tend our own PRs, plus bot PRs hosted on canonical when this identity can push there. Only query
    # that permission while such a bot PR is open; an unknown result skips optional bot work this round.
    bot_on_canonical = bool(enabled & {"rebase", "fix", "fix-ci", "bump", "lint-repair"}) and any(
        p.author_is_bot and p.head_owner == TAUCETI_OWNER for p in maintained
    )
    tend_bot = supports_external_repair and bot_on_canonical and can_push(TAUCETI) is True
    # Without push access, automatic bumps can still be tended when the queue service pushes their
    # repairs with its App (bump_push.py); other bot PRs (lint repairs) stay with accounts that can push.
    tend_bumps = tend_bot or (supports_external_repair and bot_on_canonical and bool(bump_push_service()))
    tended = [
        p
        for p in maintained
        if (
            sv.owns(p)
            or (tend_bot and p.author_is_bot and p.head_owner == TAUCETI_OWNER)
            or (tend_bumps and p.automatic_bump)
        )
        and not {label.lower() for label in p.labels} & {"keep", "hold", "wip", "human", "on-hold", "do-not-close"}
        and (allow_queue_owned or "bors-staging" not in {label.lower() for label in p.labels})
    ]
    facts = {row["pr"]["number"]: row["review"] for row in compact or []}
    gaps: set[int] = set()

    def history_ready(p):
        if not cached_only:
            return True
        covered = facts.get(p.number, {})
        ready = covered.get("issue_complete") and covered.get("review_complete")
        if not ready:
            gaps.add(p.number)
        return ready

    sv.n_open_nondraft = len(nondraft)
    sv.n_reviewable = sum(1 for p in nondraft if review_ready(p))
    sv._mine_open_prs = mine
    sv.rescope_roadmap()
    # Bucket open non-draft PRs by the STATUS_LABELS pipeline (fixed order), pairing each label's
    # total with the subset this identity authored, for the per-round "open PRs" line.
    sv.status_labels, sv.n_status_unlabeled = bucket_status_labels(nondraft, me_login, owns=sv.authored)

    # 1) rebase: tended (ours or bot-authored), conflicting or a sweep handoff for
    #    this exact head, under the per-PR budget since last verified progress.
    #    Covers a bot bump PR that main moved out from under — no bump-specific conflict resolver
    #    exists, so rebase owns the git conflict on those too. No review-round gate: a conflicting PR
    #    is rebased until it merges or CI retires it.
    foreign_repairs = []
    if "rebase" in enabled and supports_external_repair:
        from .repair_route import authorize, target

        scope = target()
        for p in nondraft if scope else []:
            if p not in tended and (p.number, p.head_oid) == (scope.pr, scope.head):
                if integration := authorize(gh, p.number, p.head_oid, p.head_ref, f"{p.head_owner}/{p.head_repo}"):
                    foreign_repairs.append(p)
    for p in tended + foreign_repairs if "rebase" in enabled else []:
        foreign = p in foreign_repairs
        labels = {label.lower() for label in p.labels}
        if labels & {"keep", "hold", "wip", "human", "on-hold", "do-not-close"}:
            continue
        if (
            cached_only
            and p.mergeable != "CONFLICTING"
            and "needs-rebase" in labels
            and not facts.get(p.number, {}).get("issue_complete")
            and not isinstance(gh, GitHub)
        ):
            gaps.add(p.number)
            continue
        handoff = foreign
        pending_handoff = False
        if not foreign and p.mergeable != "CONFLICTING" and "needs-rebase" in labels:
            compact = getattr(rs, "_survey_facts", {}).get(p.number, {})
            handoff = compact.get("issue_complete") and p.head_oid in compact["rebase_heads"]
            # Old compact records deliberately omit import-specific requests. A negative
            # generic match cannot rule them out. Planning-only passes may not go online.
            if not handoff and (not compact.get("issue_complete") or isinstance(gh, GitHub)):
                if cached_only:
                    gaps.add(p.number)
                    # The cache is a scheduling hint only. Dispatch requires a fresh
                    # exact-head request (or an independently verified Git conflict).
                    pending_handoff = handoff = True
                else:
                    handoff = gh.rebase_requested(p.number, p.head_oid)
        # Healthy tended PRs must be observed too: they replenish the budget
        # before a later main change makes them conflicting again. Test doubles
        # without persistent state retain the legacy counter interface.
        if p.automatic_bump:
            # A red dependency migration may require many conflict repairs before
            # its first green head. Existing loop backoff and quotas bound retries.
            if p.mergeable == "CONFLICTING" or handoff:
                sv.rebaseable.actionable.append(
                    Candidate(
                        p.number,
                        p.head_oid,
                        "dependency bump reconciliation",
                        rebase_budget_key=f"rebase-bump-{p.number}",
                    )
                )
            continue
        budget_error = None
        try:
            if observe := getattr(counters, "observe_rebase_progress", None):
                observe(p, handoff="needs-rebase" in labels)
        except RebaseBudgetUnavailable as error:
            budget_error = str(error)
        reason = "conflicting"
        if p.mergeable != "CONFLICTING":
            if not handoff:
                continue
            reason = (
                "check integration repair request"
                if pending_handoff
                else "authenticated request for integration repair"
            )
        c = Candidate(p.number, p.head_oid, reason, rebase_handoff=bool(handoff))
        if foreign:
            c.foreign_repair_base = integration
            c.reason = "explicitly scoped foreign-fork integration repair"
        try:
            if budget_error:
                raise RebaseBudgetUnavailable(budget_error)
            key_for = getattr(counters, "rebase_budget_key", None)
            # A handoff can start from an already green, mergeable PR. Another
            # green push cannot prove it succeeded; retain its per-PR cap.
            c.rebase_budget_key = key_for(p.number) if key_for and not handoff else f"rebase-pr-{p.number}"
            c.attempts = counters.read(c.rebase_budget_key)
            if foreign and getattr(counters, "foreign_repair_launched", lambda _: False)(p.number):
                c.attempts = max(1, c.attempts)
        except RebaseBudgetUnavailable as error:
            c.reason = f"{reason}; {error}"
            c.attempts = MAX_REBASE_ATTEMPTS
            c.budget_unread = True
        c.budget = 1 if foreign else MAX_REBASE_ATTEMPTS
        if held := incidents.declined("rebase", p.number, p.head_oid, source):
            c.reason = incidents.HELD
        elif (
            c.attempts >= c.budget
            and not (foreign or handoff or c.budget_unread)
            and sv.owns(p)
            # Closure waits until every reserved attempt has completed, as for fix: a peer's attempt in
            # progress may yet be refunded, and one a stopped worker abandoned never completes.
            and completed_attempts(counters, c.rebase_budget_key) >= c.budget
        ):
            # Dispatch closes it after re-reading the budget, the claim and the live PR.
            c.final_resolution = True
            c.reason = "rebase attempts spent; close the authored PR"
            sv.rebaseable.actionable.append(c)
            continue
        (sv.rebaseable.suppressed if held or c.attempts >= c.budget else sv.rebaseable.actionable).append(c)

    # 2) review: non-draft, build-green. Eligible when the head is NOT cleanly reviewed (a new commit
    #    or an errored round → normal review; no round budget here, CI retires a non-converging PR),
    #    OR a fresh author CONTEST reply landed since the last review at a clean head (→ contest path,
    #    bounded by the contest caps). The only worker-side stop is the review-ERROR cap: a PR whose
    #    review keeps erroring without completing a review is escalated, not silently dropped.
    def file_contest(p, reply, m):
        """Offer a re-review of `reply`, an author contest no review round has answered yet."""
        rubric = reply["rubric"]
        c = Candidate(
            p.number,
            p.head_oid,
            f"author contest on {rubric}",
            contest=rubric,
            contest_reply_id=reply["id"],
            attempts=counters.read(f"review-contest-{p.number}"),
            budget=MAX_REVIEW_CONTESTS,
            ready_at=_parse_iso8601(reply.get("created_at")),
            preferred_reviewer=_scoreboard_reviewer(m) if m is not None else "",
        )
        if not p.automatic_bump and (
            counters.read(f"review-contest-{p.number}") >= MAX_REVIEW_CONTESTS
            or counters.read(f"review-contest-{p.number}-{rubric}") >= MAX_REVIEW_CONTESTS_PER_RUBRIC
            or _review_error_state(counters, p, counters.read(f"review-err-{p.number}"), time.time()) != "ready"
        ):
            sv.reviewable.suppressed.append(c)
        else:
            sv.reviewable.actionable.append(c)

    if deep and enabled & {"review", "fix"}:
        _report_progress(progress, "checking review state")
    scope = peer_claims.scope_of(gh)
    for p in nondraft if "review" in enabled else []:
        if {label.lower() for label in p.labels} & {"hold", "wip", "human", "on-hold"}:
            continue
        if not review_ready(p) or (p.number, p.head_oid) in pending:
            continue
        # This worker or a peer on the host recently had the engine find this head's verdict already
        # published, so the head itself needs no review. A contest reply does not change the head, so
        # it is looked for before the PR is skipped: otherwise a reply posted after the record would
        # wait out the record's TTL. The lookups below read only the survey facts and the review index.
        published_at = _unchanged_review_at(counters, p.number, p.head_oid, scope)
        if published_at is not None and deep and cached_only:
            covered = facts.get(p.number, {})
            if not (covered.get("issue_complete") and covered.get("review_complete")):
                # Partial history: no scoreboard to say which replies were answered, so offer a
                # known contest reply only if it is newer than the record. Incomplete review-comment
                # coverage cannot show there is none, but a reply it did find is real.
                reply = covered.get("contest")
                created = _parse_iso8601(reply.get("created_at")) if isinstance(reply, dict) else None
                if created is not None and created >= int(published_at):
                    file_contest(p, reply, None)
                continue
        if not deep:
            if published_at is None:
                sv.reviewable.actionable.append(
                    Candidate(
                        p.number, p.head_oid, "ready for review, head not cleanly reviewed", ready_at=p.review_ready_at
                    )
                )
            continue
        if not history_ready(p):
            # A partial projection is not an empty history. Let the review engine
            # inspect the selected PR and coordinate its real per-head claim.
            # Author-action PRs are handled by their writer instead.
            if "awaiting-author" not in p.labels and "ready-to-merge" not in p.labels:
                c = Candidate(
                    p.number,
                    p.head_oid,
                    "ready for review; review history incomplete, investigate in review engine",
                    attempts=counters.read(f"review-err-{p.number}"),
                    budget=MAX_REVIEW_ERRORS,
                    ready_at=p.review_ready_at,
                    partial_history=True,
                )
                _file_review_candidate(sv, counters, p, c)
            elif "awaiting-author" in p.labels:
                # Its writer waits while an author contest is unanswered, so offer a known one here.
                # Missing review comments cannot make a reply that was found less real, but only a
                # complete issue-comment history says which scoreboard is newest and what it answered.
                covered = facts.get(p.number, {})
                reply = covered.get("contest") if covered.get("issue_complete") else None
                if reply and rs.ledger_clean_head(p.number) == p.head_oid:
                    m = rs.gh_meta(p.number)
                    through = m.data.get("replies_through")
                    if isinstance(through, int) and reply["id"] > through:
                        file_contest(p, reply, m)
            continue
        m = rs.gh_meta(p.number)
        if m.provenance == "deferred":
            continue  # the index could not be refreshed for it this survey; a later survey reads it
        if m.provenance in {"stale", "fetch_failed"}:
            if published_at is None:
                gaps.add(p.number)
            continue
        if published_at is None and rs.ledger_clean_head(p.number) != p.head_oid:
            # normal review path: the head moved or the last round errored.
            c = Candidate(
                p.number,
                p.head_oid,
                "ready for review, head not cleanly reviewed",
                attempts=counters.read(f"review-err-{p.number}"),
                budget=MAX_REVIEW_ERRORS,
                ready_at=p.review_ready_at,
                preferred_reviewer=_scoreboard_reviewer(m),
                rereview=str(m.data.get("head_sha") or p.head_oid) != p.head_oid,
                native_review=hasattr(sv, "source_repository"),
            )
            _file_review_candidate(sv, counters, p, c)
            continue
        # Head is cleanly reviewed, or its verdict was found published: only a NEW author contest
        # reply re-opens it. The engine records
        # the highest reply id it has adjudicated as `replies_through` in the scoreboard meta, so a
        # reply with a higher id is one no review round has answered yet — precise (monotonic id),
        # with no second-resolution ambiguity, and self-clearing (the contest round advances
        # replies_through past it).
        reply = rs.newest_contest_reply(p.number)
        if not reply:
            continue
        through = m.data.get("replies_through")
        if isinstance(through, int):
            if reply["id"] <= through:
                continue  # already adjudicated by some review round
        elif published_at is not None:
            # No watermark to compare with: a reply older than the published-verdict record was
            # there for the round that made it, and offering it would repeat on every survey.
            created = _parse_iso8601(reply.get("created_at"))
            if created is None or created < int(published_at):
                continue
        # A 👀 on the contesting reply claims an in-flight re-review: it suppresses a re-fire in the
        # window before the new scoreboard lands, across the WHOLE fleet (the claim is on GitHub, not
        # in a per-worker store). A claim left by a crashed worker frees itself after CONTEST_CLAIM_TTL.
        # Global discovery never reads reactions for every contest. Dispatch
        # rechecks the selected reply's claim immediately before launching.
        age = None if cached_only else gh.fresh_claim_age(reply["id"])
        if age is not None and age < CONTEST_CLAIM_TTL:
            continue
        file_contest(p, reply, m)

    if deep and "fix" in enabled:
        # 3) fix: tended (ours or bot-authored), reviewed-at-head, latest rubric blocking, under
        #    budgets. Bump PRs get reviewed like any other, so a blocking rubric on one is ours to fix
        #    (orthogonal to the bump stage, which only adapts a RED build). Every tended PR that is NOT
        #    actionable records a one-line reason in fix_waiting (awaiting first review, head moved, all
        #    green, attempts spent) so a fix-focused worker explains its idleness instead of a bare
        #    "no eligible work" — reviews are async, so a one-shot fix run can precede the scoreboard.
        for p in tended:
            # Review findings at this head can be repaired regardless of CI status.
            # Discovery uses shared cached facts; dispatch rechecks this PR's
            # head and findings before acting, independently of its build status.
            if not history_ready(p):
                # Preserve the existing fallback for build-green PRs with
                # incomplete history; a label alone is not a current finding.
                if review_ready(p) and "awaiting-author" in p.labels:
                    c = Candidate(
                        p.number,
                        p.head_oid,
                        "author action requested; cached history incomplete, investigate on PR",
                        budget=MAX_FIX_ATTEMPTS,
                        partial_history=True,
                    )
                    try:
                        c.attempts = counters.read(f"fix-{p.number}-{p.head_oid[:12]}")
                    except AttemptsUnavailable as error:
                        _suppress_uncounted(sv.needs_fix, c, error)
                        continue
                    completed = completed_attempts(counters, f"fix-{p.number}-{p.head_oid[:12]}")
                    c.final_resolution = completed >= c.budget - 1 and sv.owns(p) and not p.automatic_bump
                    if held := incidents.declined("fix", p.number, p.head_oid, source):
                        c.reason, c.final_resolution = incidents.HELD, False
                    # With every attempt reserved, only closure is left, and only on completed attempts.
                    (
                        sv.needs_fix.suppressed
                        if held or (c.attempts >= c.budget and not (c.final_resolution and completed >= c.budget))
                        else sv.needs_fix.actionable
                    ).append(c)
                continue
            meta = rs.gh_meta(p.number)
            if meta.provenance == "deferred":
                sv.fix_waiting.append((p.number, "review index not refreshed this survey"))
                continue
            blocking = rs.ledger_blocking(p.number, p.head_oid)
            try:
                per_head = counters.read(f"fix-{p.number}-{p.head_oid[:12]}")
            except AttemptsUnavailable as error:
                sv.fix_waiting.append((p.number, str(error)))
                if blocking:
                    _suppress_uncounted(sv.needs_fix, Candidate(p.number, p.head_oid, "blocking review at head"), error)
                continue
            pending_contest = False
            if blocking and str(meta.data.get("head_sha") or "") == p.head_oid:
                reply = rs.newest_contest_reply(p.number)
                through = meta.data.get("replies_through")
                through = through if isinstance(through, int) else 0
                pending_contest = bool(reply and reply["id"] > through)
            if not blocking and rs.ledger_approved(p.number, p.head_oid):
                # The fix-round cap counts rounds without an approval in between, so the heads sent
                # back before this approval no longer count (work_units._fix_cap_reached).
                peer_claims.note_approved_head(peer_claims.scope_of(gh), p.number, p.head_oid)
            disp, why = fix_disposition(
                meta,
                p.head_oid,
                review_ready(p),
                blocking,
                per_head,
                pending_contest=pending_contest,
                unlimited=p.automatic_bump,
            )
            if disp == "skip":
                continue
            if disp in ("actionable", "exhausted") and incidents.declined("fix", p.number, p.head_oid, source):
                sv.fix_waiting.append((p.number, incidents.HELD))
                sv.needs_fix.suppressed.append(
                    Candidate(p.number, p.head_oid, incidents.HELD, attempts=per_head, budget=MAX_FIX_ATTEMPTS)
                )
                continue
            if disp == "actionable":
                c = Candidate(
                    p.number,
                    p.head_oid,
                    "blocking review at head",
                    attempts=per_head,
                    budget=MAX_FIX_ATTEMPTS,
                    final_resolution=completed_attempts(counters, f"fix-{p.number}-{p.head_oid[:12]}")
                    >= MAX_FIX_ATTEMPTS - 1
                    and sv.owns(p)
                    and not p.automatic_bump,
                )
                sv.needs_fix.actionable.append(c)
                continue
            sv.fix_waiting.append((p.number, why))
            if disp == "exhausted":
                c = Candidate(
                    p.number, p.head_oid, "blocking review at head", attempts=per_head, budget=MAX_FIX_ATTEMPTS
                )
                # No attempt is left to reserve, so the only action is closure, which waits until every
                # reserved attempt has completed; one a stopped worker abandoned never does.
                completed = completed_attempts(counters, f"fix-{p.number}-{p.head_oid[:12]}")
                if sv.owns(p) and not p.automatic_bump and completed >= MAX_FIX_ATTEMPTS:
                    c.final_resolution = True
                    c.reason = "fix attempts spent; resolve or close the authored PR"
                    sv.needs_fix.actionable.append(c)
                else:
                    sv.needs_fix.suppressed.append(c)

    # 4) fix-ci: tended (ours or bot-authored), build FAILED at head, under budgets. A red bump PR is
    #    the bump stage's job (its adaptation prompt knows mathlib moved), and a red lint-repair PR is
    #    the lint-repair stage's, so fix-ci defers those; it picks up only other red PRs (ours, or
    #    any other bot-authored one).
    for p in tended if "fix-ci" in enabled else []:
        if not p.needs_ci_repair or p.head_ref.startswith((BUMP_HEAD_PREFIX, LINT_REPAIR_HEAD_PREFIX)):
            continue
        c = Candidate(p.number, p.head_oid, "build failed at head")
        try:
            per_head = counters.read(f"ci-{p.number}-{p.head_oid[:12]}")
            per_pr = counters.read(f"ci-pr-{p.number}")
        except AttemptsUnavailable as error:
            _suppress_uncounted(sv.red_ci, c, error)
            continue
        c.attempts, c.budget = per_head, MAX_CI_ATTEMPTS
        if held := incidents.declined("fix-ci", p.number, p.head_oid, source):
            c.reason = incidents.HELD
        elif (
            # Closure waits until every reserved attempt has completed, as for fix and rebase.
            ci_budget_completed(counters, p.number, p.head_oid)
            and ci_closure_supported(sv)
            and sv.owns(p)
            and not p.automatic_bump
            and p.build_failure_only
            and ci_failure_recurred_after_main_merge(counters, p.number, p.head_oid)
        ):
            # The build still fails on the head the last fix-ci attempt, this worker's or one of a peer
            # sharing its budgets, produced by merging the base branch: neither a fresh head nor a one-off infrastructure failure.
            # Dispatch closes it after re-reading the budgets, the claim and the live build status.
            c.final_resolution = True
            c.reason = "fix-ci attempts spent; close the authored PR"
            sv.red_ci.actionable.append(c)
            continue
        if held or per_head >= MAX_CI_ATTEMPTS or per_pr >= MAX_CI_PR_ATTEMPTS:
            sv.red_ci.suppressed.append(c)
        else:
            sv.red_ci.actionable.append(c)

    # 5) bump: a bump-mathlib PR (opened by the review bot) whose build is RED — mathlib moved
    #    out from under the last-known-good bump and TauCeti/ needs adapting. We adapt it; we never
    #    author a bump (the bot owns opening them, CI owns merging the green ones). This is the
    #    bump-specific CI-fixer: fix-ci defers a red bump PR here (rebase still owns its conflicts and
    #    fix still owns its review findings). An automatic bump is also taken while its build is
    #    still PENDING: a full rebuild against a new Mathlib takes hours of CI, and a worker with a
    #    warm cache finds the breakage in minutes. It stays actionable until CI is green or a round
    #    has verified the head locally (`self-tested`).
    for p in tended if "bump" in enabled else []:
        integration = p.build_success and p.bump_integration_failed
        branch = p.head_ref.startswith(BUMP_HEAD_PREFIX) or (integration and p.head_ref == "hopscotch/lkg-bump")
        pending = p.automatic_bump and not (p.build_success or p.build_failed or p.self_tested)
        if not (branch and (p.needs_ci_repair or integration or pending)):
            continue
        if {label.lower() for label in p.labels} & {
            "keep",
            "hold",
            "wip",
            "human",
            "on-hold",
            "do-not-close",
            "needs-rebase",
        }:
            continue
        c = Candidate(
            p.number,
            p.head_oid,
            "bump-mathlib, singleton integration failed"
            if integration
            else "bump-mathlib, build pending"
            if pending
            else "bump-mathlib, build red",
            bump_integration_failure=integration,
            bump_pending=pending,
            automatic_bump=p.automatic_bump,
        )
        try:
            per_head = counters.read(f"bump-{p.number}-{p.head_oid[:12]}")
            per_pr = counters.read(f"bump-pr-{p.number}")
        except AttemptsUnavailable as error:
            _suppress_uncounted(sv.bump, c, error)
            continue
        c.attempts, c.budget = per_head, MAX_BUMP_ATTEMPTS
        # One round per pending head; once CI fails, the ordinary red-build retries apply.
        if (pending and per_head) or (
            not p.automatic_bump and (per_head >= MAX_BUMP_ATTEMPTS or per_pr >= MAX_BUMP_PR_ATTEMPTS)
        ):
            sv.bump.suppressed.append(c)
        else:
            sv.bump.actionable.append(c)

    # 5b) lint-repair: the repair PR TauCeti's daily full lint opens (branch lint-repair/..., authored
    #    by the review bot) whose build is RED — main carries environment-lint violations that PR
    #    builds, which lint only changed modules, could not see, and TauCeti/ needs fixing. Like bump:
    #    we repair it and never author one (the daily lint owns opening them, CI owns merging).
    for p in tended if "lint-repair" in enabled else []:
        if not (p.head_ref.startswith(LINT_REPAIR_HEAD_PREFIX) and p.build_failed):
            continue
        c = Candidate(p.number, p.head_oid, "lint-repair, build red")
        try:
            per_head = counters.read(f"lint-repair-{p.number}-{p.head_oid[:12]}")
            per_pr = counters.read(f"lint-repair-pr-{p.number}")
        except AttemptsUnavailable as error:
            _suppress_uncounted(sv.lint_repair, c, error)
            continue
        # Report whichever budget is the binding one, so a lifetime-capped PR does not read as 0/3.
        if per_pr >= MAX_LINT_REPAIR_PR_ATTEMPTS:
            c.attempts, c.budget = per_pr, MAX_LINT_REPAIR_PR_ATTEMPTS
        else:
            c.attempts, c.budget = per_head, MAX_LINT_REPAIR_ATTEMPTS
        if per_head >= MAX_LINT_REPAIR_ATTEMPTS or per_pr >= MAX_LINT_REPAIR_PR_ATTEMPTS:
            sv.lint_repair.suppressed.append(c)
        else:
            sv.lint_repair.actionable.append(c)

    # 6) progress: a per-roadmap STATUS.md / PROGRESS.md report is due in TauCetiRoadmap. Unlike every
    #    other kind this is not about a PR of ours, so it carries a single pr=0 candidate whose reason
    #    is the cadence verdict. Deep only: the check costs an API call, and the shallow survey exists
    #    to be cheap. progress_due never raises.
    from tauceti_tools.project import active

    project = active()
    if project:
        if not project.feature("progress"):
            enabled.discard("progress")
        if not any(u.get("overlap") for u in project.raw.get("upstreams", [])):
            enabled -= {"overlap-scan", "overlap-fix"}
    if deep and "progress" in enabled:
        _report_progress(progress, "checking roadmap progress")
        due, reason = progress_due(cfg, counters)
        c = Candidate(0, "", reason or "progress report")
        (sv.progress.actionable if due else sv.progress.suppressed).append(c)
    if deep and "audit" in enabled:
        from .audit_round import audit_due

        due, reason = audit_due(cfg, counters)
        (sv.audit.actionable if due else sv.audit.suppressed).append(Candidate(0, "", reason))

    if deep and enabled & {"overlap-scan", "overlap-fix"}:
        _report_progress(progress, "checking overlaps")
        from .overlaps import survey_overlaps

        if progress is not None:
            survey_overlaps(cfg, gh, sv, progress=progress)
        else:
            survey_overlaps(cfg, gh, sv)
    sv.discovery_gaps = len(gaps)
    sv.discovery_gap_prs = sorted(gaps)
    mark_priority_reviews(sv)
    sv.next_auto_stage = _next_auto_stage(sv)
    return sv


def bump_prs(sv: Survey) -> set[int]:
    """Open automatic Mathlib bump PRs in this survey."""
    return {p.number for p in sv.open_prs if p.automatic_bump}


PRIORITY_LABELS_ENV = "TAUCETI_PRIORITY_LABELS"


def priority_labels() -> frozenset[str]:
    """The operator's priority labels, case-insensitive: TAUCETI_PRIORITY_LABELS, comma-separated
    (a label name may contain spaces). Empty (the default) switches priority off."""
    raw = os.environ.get(PRIORITY_LABELS_ENV, "")
    return frozenset(label.strip().lower() for label in raw.split(",") if label.strip())


def has_priority_label(pr: PRInfo, labels: frozenset[str] | None = None) -> bool:
    labels = priority_labels() if labels is None else labels
    return bool(labels) and any(label.lower() in labels for label in pr.labels)


def mark_priority_reviews(sv: Survey) -> None:
    """Flag the review candidates whose PR carries a priority label, so every landing order offers
    them first (landing_tier). Labels come from this survey's PR listing, read afresh each round.
    A model-free close at the review-error cap is not a review and keeps its place."""
    labels = priority_labels()
    if not labels:
        return
    flagged = {p.number for p in sv.open_prs if has_priority_label(p, labels)}
    for c in sv.reviewable.actionable + sv.reviewable.suppressed:
        if c.pr in flagged and not c.close_at_review_cap:
            c.priority = True


def priority_note(sv: Survey) -> str:
    """One log line naming this survey's actionable priority reviews, or "" when there are none."""
    prs = sorted({c.pr for c in sv.reviewable.actionable if c.priority})
    if not prs:
        return ""
    return f"review: {len(prs)} PR(s) labelled {', '.join(sorted(priority_labels()))} offered first: " + ", ".join(
        f"#{pr}" for pr in prs
    )


# Landing tiers: work is offered by how close it brings a PR to landing, not by a strict stage
# cascade (which let several hundred visible fixes starve every review, and so every approval).
# Automatic Mathlib bumps and bump-stage repairs come first (tier 0, see cascade). Then conflict rebases (rare, and a
# conflicting PR cannot land; reviewing or fixing it first would be redone after the rebase moves
# its head) and re-reviews of PRs already reviewed at an earlier head or author contests: the next
# verdict can approve them. Every other Forgejo review (a first review, or a retry at a head whose
# review errored) shares that tier, whoever authored the PR: a both-forge fleet always has a fix
# left on Forgejo, so behind the fixes no such review was ever offered (several hundred of our own
# first reviews, then every contributor's). Reviews within a tier are
# drawn in one age-weighted random order, so neither kind starves the other. Then repairs of
# changes-requested or red PRs. Then GitHub first reviews, then overlap work. A review of a PR with
# an operator priority label (TAUCETI_PRIORITY_LABELS) joins the bumps in tier 0.
LANDING_TIERS = {
    "bump": 0,
    "rebase": 1,
    "lint-repair": 2,
    "progress": 2,
    "audit": 2,
    "fix-ci": 2,
    "fix": 2,
    "review": 3,
    "overlap-fix": 5,
    "overlap-scan": 6,
}


def landing_tier(stage: str, candidate: Candidate, bumps=frozenset()) -> int:
    if candidate.pr in bumps or (stage == "review" and candidate.priority):
        return 0
    if stage == "review" and (candidate.rereview or candidate.contest or candidate.native_review):
        return 1
    return LANDING_TIERS.get(stage, 7)


def age_spread(candidates: list, rng=random) -> list:
    """An oldest-first weighted random permutation (older PRs up to four times as likely to come
    first), so concurrent workers spread over the queue while old work still drains first. Age is
    the PR number's rank: numbers are assigned in creation order."""
    if len(candidates) < 2:
        return list(candidates)
    ranked = sorted(candidates, key=lambda c: c.pr)
    keyed = []
    for index, candidate in enumerate(ranked):
        weight = 1.0 + 3.0 * (len(ranked) - 1 - index) / (len(ranked) - 1)
        draw = max(float(rng.random()), 1e-300)
        keyed.append((-math.log(draw) / weight, candidate))
    keyed.sort(key=lambda item: item[0])
    return [candidate for _, candidate in keyed]


def review_first_rank(stage: str, rank: int) -> bool:
    """False for the reviews a review-first worker offers ahead of the landing order: re-reviews
    and first reviews, though not an automatic bump's review (bumps lead anyway) or overlap work."""
    return not (stage == "review" and 0 < rank < LANDING_TIERS["overlap-fix"])


def cascade(sv: Survey, stages, listed=frozenset(), *, tier=None, review_first=False) -> list[tuple[str, Candidate]]:
    """Actionable (stage, candidate) pairs in the order a round offers them.

    Every stage's work on an automatic Mathlib bump comes first, in stage order: its conflicts,
    red build, review findings and pending reviews. Main moves faster than an ordinary queue
    position allows a bump round to start, so a bump that waits behind unrelated work goes stale
    again before it can be admitted. Reviews of priority-labelled PRs share that lead (after the bump
    repairs, by stage order). Everything else follows in landing-tier order (LANDING_TIERS),
    in stage order within a tier and the stage's own order within a stage. `tier` keeps one tier.
    `review_first` moves re-reviews, then first reviews, ahead of every other tier but the bumps.

    Within each maintenance/review stage, prefer this account's listed PRs among its own
    non-bump positions. Other authors and automatic bumps keep their positions; no candidate
    moves across stages, so target priority cannot overtake lint repair or progress reports.
    """
    bumps = bump_prs(sv)
    pairs = [(stage, c) for stage in stages for c in sv.kind(stage).actionable]

    def rank(pair):
        tier_rank = landing_tier(*pair, bumps)
        return review_first and tier_rank > 0 and review_first_rank(pair[0], tier_rank), tier_rank

    pairs.sort(key=rank)  # stable: stage order within a tier
    if tier is not None:
        pairs = [pair for pair in pairs if landing_tier(*pair, bumps) == tier]
    if not listed:
        return pairs
    own = {p.number for p in sv.open_prs if sv.owns(p)} - bumps
    for stage, rank in {(kind, landing_tier(kind, c, bumps)) for kind, c in pairs}:
        if stage not in ("rebase", "fix-ci", "fix", "review"):
            continue
        # Listed PRs move ahead only within their own stage and landing tier.
        slots = [
            i
            for i, (kind, c) in enumerate(pairs)
            if kind == stage and c.pr in own and landing_tier(kind, c, bumps) == rank
        ]
        ranked = sorted((pairs[i] for i in slots), key=lambda pair: pair[1].pr not in listed)
        for i, pair in zip(slots, ranked, strict=True):
            pairs[i] = pair
    return pairs


def _next_auto_stage(sv: Survey) -> str | None:
    if hasattr(sv, "source_repository"):
        return None  # Source inventory supplies no scheduling or publication authority.
    for stage, _ in cascade(sv, AUTO_STAGES):
        return stage
    if not sv.roadmap_backpressure:
        return "roadmap"
    return None
