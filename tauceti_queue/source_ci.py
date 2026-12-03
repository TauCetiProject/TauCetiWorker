"""Connect durable source requests to trusted execution observations.

This component owns request/CI evidence only. Native approval, sandboxing and
source publication remain with the source port and controller.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from tauceti_tools import ci_candidate as cc
from tauceti_tools.ci_candidate_evidence import EvidenceUnavailable

from .ci_requests import MissingCandidateObjects
from .ports import DispatchNotAccepted, PromotionRefused
from .store import loads


class NoOwner(EvidenceUnavailable):
    """A complete listing found no live or unreadable run and no run proves ownership."""


class RunDeleted(EvidenceUnavailable):
    """GitHub no longer has the owned run (404), so it can never report a result."""


@dataclass(frozen=True)
class LateRun:
    """An owned run of an attempt the controller had stopped waiting for (decision 304).

    `owner` says whether it is the run the ledger selected as the attempt's owner; only that run can
    carry the attempt's verified `result`, read exactly as `SourceCandidateCI.observe` reads it."""

    attempt: dict
    run: object
    owner: bool
    result: dict | None = None


# Live run statuses, best first: a run already building is further along than one still queued.
_LIVE_RANK = {"in_progress": 0, "queued": 1}


def live_rank(run):
    """Sort key putting the run furthest along first: in progress before queued, then the one that
    started (or was created) earliest. `None` for a run that is not live."""
    if run.status not in _LIVE_RANK:
        return None
    when = run.started_at if run.status == "in_progress" else None
    when = when if when is not None else run.created_at
    return (_LIVE_RANK[run.status], float("inf") if when is None else when, int(run.run_id))


@dataclass(frozen=True)
class SourceDispatch:
    frozen: object
    execution: object = field(repr=False)


class SourceCandidateCI:
    def __init__(self, ledger, execution, *, clock):
        self.ledger, self.execution, self.clock = ledger, execution, clock

    @staticmethod
    def accepted(members):
        return tuple(
            cc.Member(member["number"], member["accepted_head"]) for member in members if not member.get("withdrawn")
        )

    def prepare(self, head, members, request_id, *, fetch_missing=None):
        attempt = dict(
            batch_id=head["id"],
            batch_version=head["version"],
            head_sha=head["tip"],
            base_sha=head["base"],
            base_ref=self.ledger.policy.base_branch,
            request_id=request_id,
        )
        accepted = self.accepted(members)
        try:
            return self.ledger.prepare(attempt, accepted)
        except MissingCandidateObjects as error:
            if fetch_missing is None:
                raise
            recovered = set()
            for member in accepted:
                if member.head in error.heads and member.head not in recovered:
                    if fetch_missing(member.pr, member.head):
                        recovered.add(member.head)
            return self.ledger.prepare(attempt, accepted)

    def freeze(self, attempt_id, members, *, prepared=None):
        return self.ledger.freeze(attempt_id, self.accepted(members), now=self.clock(), prepared=prepared)

    def prepare_source(self, attempt_id, source):
        frozen = self.ledger.load(attempt_id)
        if getattr(source, "repository_identity", None) != frozen.policy.source:
            raise ValueError("candidate source port belongs to another repository")
        self.execution.preflight(frozen)
        self.ledger.restore_membership(frozen)
        source.retain_candidate(frozen)
        return SourceDispatch(frozen, self.execution.preflight(frozen))

    def dispatch(self, attempt_id, *, prepared):
        # All snapshot/database reads occur before the send claim. Validate the
        # process-local binding without loading a request after claiming it.
        if not isinstance(prepared, SourceDispatch) or prepared.frozen.attempt_id != attempt_id:
            raise DispatchNotAccepted("source dispatch preparation belongs to another attempt", retryable=False)
        return self.execution.dispatch(prepared.frozen, prepared=prepared.execution)

    def observe(self, attempt_id):
        frozen = self.ledger.load(attempt_id)
        owner = self.ledger.owner_run(attempt_id)
        unavailable = False
        if owner is None:
            unavailable = self._discover(frozen)
            owner = self.ledger.owner_run(attempt_id)
        if owner is None:
            # Only a complete listing with nothing live or unreadable may fail
            # open (the controller resends after its dispatch timeout). Listing
            # and API errors stay plain EvidenceUnavailable and keep waiting.
            if unavailable:
                raise EvidenceUnavailable("source dispatch ownership cannot be completely reconciled")
            raise NoOwner("source dispatch has no verified owner")
        try:
            return self.execution.observe(frozen, owner, owned=True)
        except EvidenceUnavailable:
            if self._deleted(frozen, owner):
                raise RunDeleted(f"owned run {owner} is no longer on GitHub") from None
            raise

    def progress(self, attempt_id, run):
        """`run` with its GitHub job and step phases, or `None` when the execution cannot read them.

        Only the ledger's owned run is read. Phases are display and stall context only.
        """
        progress = getattr(self.execution, "progress", None)
        if progress is None or self.ledger.owner_run(attempt_id) != run.run_id:
            return None
        return progress(self.ledger.load(attempt_id), run)

    def _deleted(self, frozen, run_id):
        deleted = getattr(self.execution, "deleted", None)
        return deleted is not None and deleted(frozen, run_id)

    def _status(self, frozen, run_id):
        """Current run status, or None when GitHub has deleted the run."""
        try:
            return self.execution.status(frozen, run_id)
        except EvidenceUnavailable:
            if self._deleted(frozen, run_id):
                return None
            raise

    def _discover(self, frozen):
        attempt = self.ledger.store.row("ci_attempts", {"id": frozen.attempt_id})
        known = {row["run_id"] for row in self.ledger.owned_runs(frozen.attempt_id)}
        observations, unavailable = self.execution.discover(
            frozen, since=attempt["sent_at"] or attempt["dispatched_at"], known_run_ids=known
        )
        for observation in observations:
            if observation.ownership is None:
                if observation.run.run_id not in known:
                    raise ValueError("unowned discovery has no verified ownership proof")
                continue
            self.ledger.record_owned_run(frozen.attempt_id, observation.run, observation.ownership, now=self.clock())
        return unavailable

    def _ownership(self, run_id):
        """The stored ownership row, its request snapshot row and its receipt for `run_id`.

        Only `record_owned_run` writes these rows, after the trusted artifact reader verified the
        proof, so they establish ownership without parsing the frozen request or its policy again."""
        binding = self.ledger.store.get_setting(self.ledger.binding_key)
        row = self.ledger.store.row("ci_request_runs", {"execution_id": binding["execution"]["id"], "run_id": run_id})
        if row is None:
            raise ValueError("execution run is not owned by this source ledger")
        request = self.ledger.store.row("ci_requests", {"request_digest": row["request_digest"]})
        if request is None:
            raise ValueError("owned execution request snapshot is unavailable")
        return binding, request, loads(row["receipt_json"])

    def _owned(self, run_id):
        _binding, request, proof = self._ownership(run_id)
        return self.ledger.load(request["attempt_id"]), proof

    def read_run(self, run_id):
        frozen, _proof = self._owned(run_id)
        return self.execution.status(frozen, run_id)

    def cancel_run(self, run_id):
        # A superseded attempt may have been frozen under a policy schema this service no longer
        # parses; cancelling its run must not depend on reloading it (`_ownership`).
        binding, request, proof = self._ownership(run_id)
        execution = cc.RepositoryIdentity.parse(binding["execution"])
        return self.execution.cancel(execution, run_id, request_digest=request["request_digest"], proof=proof)

    def live_attempt(self, attempts, *, discover_completed=False, exclude_runs=frozenset()):
        """The attempt and live owned run furthest along (`live_rank`), or `None` when none is live.

        Every attempt is looked at, not only the newest: when GitHub creates runs late several
        attempts of one tip can have live runs, and the one already building is the one to keep. Runs
        in `exclude_runs` (being cancelled) are never returned. A run or attempt that cannot be read
        is skipped while another verified live run is found; with none, its error is raised."""
        live, failure = [], None
        for attempt in reversed(attempts):
            if attempt["cancelled_at"] is not None:
                continue
            if attempt["dispatch_state"] not in {"accepted", "sending", "uncertain"}:
                continue
            try:
                runs, error = self._live_runs(attempt, discover_completed, exclude_runs)
            except Exception as caught:  # noqa: BLE001 - raised below unless a verified live run was found
                runs, error = [], caught
            live.extend((attempt, run) for run in runs)
            failure = failure or error
        if not live:
            if failure is not None:
                raise failure
            return None
        # `live` is newest attempt first; `min` keeps the first of equal ranks.
        return min(live, key=lambda pair: live_rank(pair[1]))

    def _live_runs(self, attempt, discover_completed, exclude_runs):
        """The attempt's live owned runs not in `exclude_runs`, and the first error reading any run."""
        frozen = self.ledger.load(attempt["id"])
        failure = None

        def live(rows):
            nonlocal failure
            found = []
            for row in rows:
                if row["run_id"] in exclude_runs:
                    continue
                try:
                    run = self._status(frozen, row["run_id"])
                except Exception as error:  # noqa: BLE001 - one unreadable run hides no other
                    failure = failure or error
                    continue
                if run is not None and run.status in {"queued", "in_progress"}:
                    found.append(run)
            return found

        known = self.ledger.owned_runs(attempt["id"])
        found = live(known)
        if found:
            return found, failure
        # Completed owned attempts need no historical full-repository scan
        # on every automatic retry. An explicit operator retry additionally
        # discovers late duplicates; background cleanup is a separate gate.
        if known and not discover_completed:
            return [], failure
        # A complete listing with no owner and nothing live does not block
        # a resend: nothing is running that a new dispatch would duplicate.
        if self._discover(frozen):
            raise EvidenceUnavailable("source dispatch ownership cannot be completely reconciled")
        # A duplicate event can produce several valid runs. A completed
        # selected owner does not authorize cancelling another live run.
        return live(self.ledger.owned_runs(attempt["id"])), failure

    def late_runs(self, attempts):
        """Every owned run GitHub has created for `attempts`, attempts the controller closed or set
        aside before their runs appeared (decision 304).

        Ownership is established exactly as for a current attempt: discovery records a run only with
        a verified request receipt or result artifact for the attempt's frozen request (`_discover`,
        `RequestLedger.record_owned_run`), and a run whose title merely matches is never returned. A
        completed owner run carries its verified result, read through `observe`. An attempt whose runs
        cannot be read is left out of this scan; nothing here grants a landing."""
        found = []
        for attempt in attempts:
            try:
                frozen = self.ledger.load(attempt["id"])
                # Every scan lists again: GitHub can create another run for the same dispatch later.
                # An incomplete listing still leaves the runs already proven ours to act on.
                self._discover(frozen)
                owner = self.ledger.owner_run(attempt["id"])
                runs = []
                for row in self.ledger.owned_runs(attempt["id"]):
                    run = self._status(frozen, row["run_id"])
                    if run is None:
                        continue
                    result = None
                    if row["run_id"] == owner and run.status == "completed":
                        observation = self.observe(attempt["id"])
                        if observation.run.run_id != owner:
                            continue
                        run, result = observation.run, observation.result
                    runs.append(LateRun(attempt, run, row["run_id"] == owner, result))
            except (EvidenceUnavailable, ValueError, OSError):
                continue
            found.extend(runs)
        return found

    def late_pass_matches(self, attempt_id, head, members):
        """Whether the attempt's frozen request is exactly `head` as it stands: the same batch, version,
        tip and base, and the same accepted members. A late pass is adopted only then."""
        request = self.ledger.load(attempt_id).request
        return (request.batch_id, request.batch_version, request.head, request.base) == (
            head["id"],
            head["version"],
            head["tip"],
            head["base"],
        ) and request.accepted_members == self.accepted(members)

    def verify_promotion(self, attempt_id, members, source):
        frozen = self.ledger.load(attempt_id)
        expected = self.accepted(members)
        if frozen.request.accepted_members != expected:
            raise PromotionRefused("source membership changed after its CI request was frozen")
        observation = self.observe(attempt_id)
        if observation.result is None or observation.result.get("classification") != "passed":
            raise EvidenceUnavailable("source promotion has no current verified passing result")
        if getattr(source, "repository_identity", None) != frozen.policy.source:
            raise PromotionRefused("promotion source belongs to another repository")
        source.verify_candidate_approval(frozen)
