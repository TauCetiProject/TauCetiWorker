"""Queue source and execution ports, plus the records exchanged with them.

Source reads/publication/authority and CI dispatch/verdicts/declarations are
separate protocols. GitHubPort combines them for the existing adapter and local
fixture. Repository arguments retain their legacy owner/name meaning until the
qualified source/execution binding and request/result adapters are integrated.
Timestamps are Unix seconds; None means unknown or not yet.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from .task_identity import TASK_SCHEMA, TaskBinding


class DispatchNotAccepted(RuntimeError):
    """Execution backend proves this dispatch was not accepted; retry may be scheduled."""

    def __init__(self, message: str, *, retry_at: float | None = None, retryable: bool = True) -> None:
        super().__init__(message)
        self.retry_at = retry_at
        self.retryable = retryable


class PromotionRefused(RuntimeError):
    """Trusted source evidence permanently refuses this exact promotion.

    Transport, decoding and unavailable authority are observation failures;
    only an authoritative refusal should use this type.
    """


class GitHubUnavailable(RuntimeError):
    """GitHub could not answer (rate limit, 5xx, network error), as opposed to answering no.

    Raised by `repository_admin` and the adapter's `user_for_token` so callers can keep serving a
    cached answer instead of refusing or granting anything new during a quota outage.
    """


@dataclass(frozen=True)
class PullRequest:
    """A pull request as read from GitHub at one moment."""

    number: int
    head_sha: str
    base_ref: str
    title: str
    body: str
    author_login: str
    state: str  # "open" or "closed"
    draft: bool = False
    labels: tuple[str, ...] = ()


@dataclass(frozen=True)
class BotPullRequest:
    """An open PR authored by a GitHub App, as the automatic bump (`bump_auto.py`) reads it.

    `author_bot` is GitHub's own account type (`Bot`), so a user called `tauceti-review-bot[bot]` cannot
    pass for the App; `mergeable` is GitHub's `MERGEABLE`, `CONFLICTING` or `UNKNOWN`."""

    number: int
    head_sha: str
    head_ref: str
    head_repo: str
    base_ref: str
    author_login: str
    author_bot: bool
    draft: bool
    labels: tuple[str, ...]
    mergeable: str
    title: str = ""


@dataclass(frozen=True)
class OpenPullRequest:
    """One open PR from the repository listing, with the review App's `merge eligibility` check runs on its head.

    `eligibility_checks` are check-run records in the REST shape `eligibility.latest` reads (`id`,
    `name`, `app.id`, `head_sha`, `status`, `conclusion`, `external_id`, `completed_at`, `html_url`),
    already restricted to the review App's checks of that name; empty when the head carries none.
    """

    number: int
    head_sha: str
    base_ref: str
    draft: bool = False
    eligibility_checks: tuple[dict[str, Any], ...] = ()
    # Complete primary policy inputs from the same discovery, without reading diff paths.
    admission: dict[str, Any] | None = None


@dataclass(frozen=True)
class AdmissionSnapshot:
    """Fresh source evidence; obtaining it never executes code from the PR."""

    pull: PullRequest
    merge_base_sha: str
    paths: tuple[str, ...]
    comments: tuple[dict[str, Any], ...]
    statuses: dict[str, str]
    diff_version: str = ""
    discovery_version: str = ""
    self_tested: bool = False  # Inline scope eligibility (any author), never a workflow receipt.
    # Failed PR-level diff guards (diff_guard.violations) for heads admission measured; empty passes.
    diff_guard: tuple[str, ...] = ()
    # An admin's `large-refactor` label on this head (`ci_git.large_refactor_approved`): the
    # review-size caps do not apply to it at admission, in repair or in staging.
    large_refactor: bool = False

    def source(self) -> dict[str, Any]:
        return {
            "head": self.pull.head_sha,
            "base_ref": self.pull.base_ref,
            "state": self.pull.state,
            "draft": self.pull.draft,
            "body": self.pull.body,
            "labels": list(self.pull.labels),
            "comments": list(self.comments),
            "statuses": self.statuses,
            "merge_base": self.merge_base_sha,
            "diff_version": self.diff_version,
        }


@dataclass(frozen=True)
class CandidatePhase:
    """One build phase of a candidate run, as the workflow publishes it (preparation, cache restore, build, audits, lint)."""

    name: str
    started_at: float | None
    completed_at: float | None
    status: str  # "queued", "in_progress", "completed", "skipped"
    detail: str = ""  # free text, for instance module counts


@dataclass(frozen=True)
class CandidateRun:
    """The workflow run that `dispatch_candidate` started for one (batch, head, base), with its placement and progress.

    `diagnostics` are the source findings the adapter extracted from the run's annotations, logs
    or finalizer summary once the run completed: dicts with at least `module`, `kind` (`compiler`,
    `audit`, `lint`, `infrastructure`) and `message`. The controller hands them to the repair task
    unchanged and uses `kind == "infrastructure"` findings only for classification.
    """

    run_id: str
    attempt: int
    status: str  # "queued", "in_progress", "completed"
    conclusion: str | None  # "success", "failure", "cancelled", "timed_out", "skipped", "stale", ...
    created_at: float | None
    started_at: float | None
    completed_at: float | None
    runner_name: str | None
    runner_labels: tuple[str, ...]
    host: str | None
    phases: tuple[CandidatePhase, ...] = ()
    diagnostics: tuple[dict[str, Any], ...] = ()
    display_title: str = ""
    html_url: str = ""
    updated_at: float | None = None  # the run's `updated_at`, which GitHub moves as its jobs report


@dataclass(frozen=True)
class Status:
    """A commit status (one context on one SHA). `run_id` is the run whose finalizer posted it, when known."""

    state: str  # "pending", "success", "failure", "error"
    description: str
    target_url: str
    updated_at: float | None
    run_id: str | None
    # The login of the account that posted it, when the read reports one (GraphQL `creator`).
    creator: str = ""


@dataclass(frozen=True)
class FastForwardResult:
    """Outcome of a fast-forward of a branch from `expected_parent` to a tip."""

    ok: bool
    actual_parent: str | None  # the branch tip GitHub reported when the update was refused or when known
    error: str = ""


@dataclass(frozen=True)
class GitHubRateLimit:
    remaining: int
    reset_at: float


class SourcePort(Protocol):
    """Source reads, retained refs, publication and repository authority.

    Calls retain their legacy repository argument; qualified source bindings and
    execution request/result contracts are required before Forgejo activation.
    Implementations must be safe across the loop and HTTP server threads.
    """

    def fetch_pr(self, repo: str, number: int) -> PullRequest: ...

    def fetch_refs(self, repo: str, refspecs: Sequence[str]) -> None:
        """Bring the named objects into the service's local clone (`git fetch origin <refspec>...`)."""
        ...

    def fast_forward(self, repo: str, branch: str, expected_parent: str, tip: str) -> FastForwardResult: ...

    def update_ref(self, repo: str, ref: str, sha: str) -> None:
        """Create or move a ref (used for the retained `refs/tauceti-queue/...` namespace)."""
        ...

    def update_refs(self, repo: str, updates: Sequence[tuple[str, str]]) -> None:
        """Create or move several refs in one push (`(ref, sha)` pairs); the controller falls back to
        `update_ref` for each when the batched push fails, or when a port lacks this method."""
        ...

    def post_comment(self, repo: str, number: int, body: str, marker: str, *, recovery_head: str | None = None) -> str:
        """Post (or update) the comment carrying `marker`; returns the comment id. With `recovery_head`
        the comment is a head-bound recovery request: see `recovery_body`."""
        ...

    def set_labels(self, repo: str, number: int, add: Sequence[str], remove: Sequence[str]) -> None: ...

    def ensure_label(self, repo: str, name: str, color: str, description: str) -> None:
        """Create the repository label `name` unless it exists; an existing label is left as it is."""
        ...

    def close_pr(self, repo: str, number: int, title: str) -> None:
        """`PATCH pulls/<number> {state: closed, title}` for a landed or rejected member (not GitHub's merged state)."""
        ...

    def repository_admin(self, login: str) -> bool:
        """Whether `login` has admin permission on the repository (the `security_audit.require_admin` predicate).

        Raises `GitHubUnavailable` when GitHub could not answer; the controller then serves its cached answer.
        """
        ...

    def rate_limit(self) -> tuple[int, float]:
        """(remaining calls, unix time of the reset)."""
        ...

    def eligibility_checks(self, repo: str, head: str) -> list[dict[str, Any]]:
        """Every `merge eligibility` check run on `head`, any App, as Bors lists them (`filter=all`)."""
        ...

    def pr_merge_base(self, repo: str, number: int, head_sha: str) -> str | None:
        """The merge base of the PR's head and its base branch, or None when the head is no longer live."""
        ...

    def list_open_pull_requests(self, repo: str, *, review_app_id: int) -> list[OpenPullRequest]:
        """Every open PR with the review App's `merge eligibility` check runs on its head (the approval poll's listing)."""
        ...


class ExecutionPort(Protocol):
    """Candidate execution, observations, verdicts and compiled declarations.

    This port supplies execution evidence, never source publication or approval.
    Legacy implementations still receive the source repository name as context;
    separating this interface alone does not bind another execution repository.
    """

    def declaration_names(self, repo: str, head_sha: str) -> dict:
        """Compiled added names from the exact accepted revision's trusted PR-build log, or unknown."""
        ...

    def dispatch_candidate(
        self,
        repo: str,
        *,
        head_sha: str,
        base_sha: str,
        base_ref: str,
        batch_id: str,
        members: Sequence[int],
        repair_outputs_revs: Sequence[str] = (),
        attested: bool = False,
    ) -> str:
        """`repository_dispatch` of `pr-build.yml` with event `tauceti-bors-staging`; returns a dispatch id.

        `repair_outputs_revs` names the revisions whose published build outputs CI may restore when
        none are published for `head_sha`, in the order to try them. `attested` sends event
        `tauceti-bors-attested` instead (decision 200): the attested landing, which builds nothing.
        """
        ...

    def find_candidate_run(
        self, repo: str, *, batch_id: str, head_sha: str, base_sha: str, since: float | None = None
    ) -> CandidateRun | None:
        """The run whose display title is `bors branch=<base_ref> batch=<batch_id> head=<head_sha> base=<base_sha>`.

        `since` is the dispatch time of the attempt being observed: an infrastructure re-dispatch
        of the same head, base and batch produces a second run with the same title, and the newest
        run created at or after `since` (less a minute of skew) is the one that answers for it.
        """
        ...

    def read_run(self, repo: str, run_id: str, *, with_jobs: bool = False) -> CandidateRun | None:
        """A direct read of one run (`GET /repos/{repo}/actions/runs/{run_id}`); `None` when GitHub has no such run.

        The controller reads a run directly before it declares an in-progress run lost, and when a run
        it was bound to no longer appears in the listing `find_candidate_run` reads.
        """
        ...

    def cancel_run(self, repo: str, run_id: str) -> str:
        """Cancel a queued or in-progress run (`POST /repos/{repo}/actions/runs/{run_id}/cancel`).

        Returns `cancelled`, or `already-completed` when the run had finished; raises on any other failure.
        The controller cancels the runs of attempts a newer dispatch, a landing or a rebuild superseded.
        """
        ...

    def retry_status_delivery(self, repo: str, run_id: str, run_attempt: int, *, base_ref: str) -> None:
        """Request the existing retained-intent reporter for an exact original run/attempt."""
        ...

    def commit_status(self, repo: str, sha: str, context: str) -> Status | None: ...


class GitHubPort(SourcePort, ExecutionPort, Protocol):
    """Compatibility protocol for the existing combined GitHub adapter."""


# --- records exchanged with workers over the task API ---------------------------------------------


@dataclass
class TaskMember:
    """A member as the repair task sees it: identity, accepted source, current commit and provenance.

    `no_repair`: the PR carries a `no_repair_labels` label, so the agent must not edit it; if its content
    needs a change the agent reduces it to an empty commit and names the interacting PR, file and finding
    in the appended message. `withdrawn`: the queue already withdrew it that way; it stays an empty commit.
    `large_refactor`: an admin's label lifts the review-size caps for its commit, as in staging.
    """

    source_pr: str
    number: int
    accepted_head: str
    commit: str | None
    provenance: str  # "clean" or "edited"
    title: str = ""
    description: str = ""
    author: str = ""
    explanation: str = ""
    retained_ref: str = ""
    no_repair: bool = False
    withdrawn: bool = False
    declaration_names: dict[str, Any] = field(default_factory=dict)
    # Admission found an admin's `large-refactor` label on the accepted head: no review-size caps.
    large_refactor: bool = False


@dataclass
class Task:
    """A claimed repair, rebase-conflict or prepare task.

    `base` and `tip` are the chain the agent starts from. For a `rebase_conflict` task `onto` is
    the canonical commit the replacement chain must be based on and `tip` the chain that failed to
    replay; a `pre_rebase` task is the same for the oldest open batch with `onto` the head's tip; for
    a `repair` task `onto` equals `base`, and so for a `prepare` task, which builds and repairs an open
    batch on its own base before it seals and carries no diagnostics. `diagnostics` are the CI findings
    (repair) or the failed replay's conflict evidence (rebase conflict, pre-rebase, the latter with a
    `cross_batch` entry). `retained_refs` name the refs under
    which the inputs and the current chain can be fetched.
    """

    task_id: int
    kind: str  # "repair", "rebase_conflict", "pre_rebase" or "prepare"
    repository: str
    batch_id: int
    batch_version: int
    base: str
    tip: str
    onto: str
    members: list[TaskMember]
    diagnostics: list[dict[str, Any]]
    retained_refs: list[str]
    submission_ref: str
    claim_token: str
    expires_at: float
    instruction: str
    created_at: float
    extra: dict[str, Any] = field(default_factory=dict)
    # The revisions whose published repair outputs the worker restores before the agent runs, in
    # order: for `pre_rebase` the head's tips then its base, for `prepare` the batch's previous tips
    # then its base, for the head's `repair` and `rebase_conflict` its tips then its base and main.
    warm_revs: list[str] = field(default_factory=list)
    binding: TaskBinding | None = None

    def to_dict(self) -> dict[str, Any]:
        record = {
            "task_id": self.task_id,
            "kind": self.kind,
            "repository": self.repository,
            "batch_id": self.batch_id,
            "batch_version": self.batch_version,
            "base": self.base,
            "tip": self.tip,
            "onto": self.onto,
            "members": [dict(vars(member)) for member in self.members],
            "diagnostics": self.diagnostics,
            "retained_refs": self.retained_refs,
            "submission_ref": self.submission_ref,
            "claim_token": self.claim_token,
            "expires_at": self.expires_at,
            "instruction": self.instruction,
            "created_at": self.created_at,
            "extra": self.extra,
            "warm_revs": list(self.warm_revs),
        }
        mixed = self.extra.get("mixed_binding")
        if mixed is not None and self.binding is None:
            from .mixed_identity import SourceNumber, encode
            from .mixed_tasks import SCHEMA, validate

            record.update(schema=SCHEMA, mixed_binding=mixed)
            for member, original in zip(record["members"], self.members, strict=True):
                number = original.number
                member["number"] = int(number)
                member["source_identity"] = (
                    number.source.record() if isinstance(number, SourceNumber) else mixed["github"]
                )
            validate(record)
            record = encode(record)
        if self.binding is not None:
            # Old runners require repository and must refuse this schema rather
            # than silently fetching/pushing owner/name on GitHub.
            record.pop("repository")
            record["schema"] = TASK_SCHEMA
            record["binding"] = self.binding.record()
            for member in record["members"]:
                member["source_identity"] = self.binding.pull_key(member["number"])
        return record


@dataclass
class Adoption:
    """The controller's answer to a submitted chain.

    `accepted` confirms adoption. `already-adopted` replays a receipt for the exact claim/tip
    after a lost response (no new adoption; version is None). Otherwise the chain is now the batch's
    authoritative tip at `version`. A rejected
    submission keeps its commits retained under `retained_ref` so they can be reused; `reason` is a
    stable code (`claim-expired`, `claim-superseded`, `version-mismatch`, `not-authorized`,
    `invalid-chain`, `explanation-required`, `no-repair-edited`, `unknown-task`) and `violations` carries the chain
    tool's findings when there are any.
    """

    accepted: bool
    reason: str
    task_id: int
    batch_id: int | None
    version: int | None
    tip: str | None
    retained_ref: str | None
    violations: list[dict[str, Any]] = field(default_factory=list)
    provenance: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return vars(self) | {"violations": list(self.violations), "provenance": dict(self.provenance)}


REPAIR_CHECKPOINT = "repair-checkpoint"

AGENT_INSTRUCTION = (
    "Resolve the reported conflicts or CI failures in this batch. Preserve the constituent PRs' intent as best "
    "you can; where they conflict, use your judgment to choose the best alternative or combination. Update the "
    "constituent commits, retaining their source PR identities. When you change a commit's content, append a very "
    "concise explanation of what changed and why to its existing message. If a contribution cannot be made to "
    "pass, reduce it to the part that does, down to an empty commit, and say so in its message."
)


RECOVERY_HEAD = re.compile(r"[0-9a-f]{40}")


def recovery_body(body: str, recovery_head: str | None) -> str:
    """`body` as the queue publishes it. Quoted text (agent explanations, CI findings) never adds a
    `<!--tauceti-...-->` marker; a recovery request then gets the one rebase marker for its head."""
    body = body.replace("<!--tauceti-", "&lt;!--tauceti-").rstrip()
    if recovery_head is None:
        return body
    if not RECOVERY_HEAD.fullmatch(recovery_head):
        raise ValueError("a recovery request needs a full commit id")
    return f"{body}\n\n<!--tauceti-rebase:v1 {recovery_head}-->"
