"""The observation and candidates feeds' `ControllerFeedSource` as it was before the feeds read only the
records they report (tauceti_queue/feeds.py at dfaf7d1f), kept verbatim as `FullReadSource` so that
tests/queue_feed_scale.py can check the current source gives identical documents. Do not edit or
"fix" it: it is the reference, not production code."""

# ruff: noqa

from __future__ import annotations

import json
from collections.abc import Sequence

from tauceti_queue.feeds import (
    ADMISSION_LIMIT,
    CANDIDATE_LIMIT,
    AdmissionView,
    BatchView,
    CandidateView,
    EventView,
    MemberView,
    OutcomeView,
)

BATCH_STATES = {"open": "waiting", "head": "waiting", "landed": "ok", "removed": "canceled"}


def _micro(seconds) -> int:
    return int(round(float(seconds or 0) * 1_000_000))


class FullReadSource:
    """`FeedSource` over `tauceti_queue.controller.Controller`'s store (inputs, batches, members,
    ci_attempts, journal), mapping its states to Bors's: the open batch is `waiting`, the head is
    `running` while a CI attempt is pending and `waiting` otherwise, a landed batch `ok`, a removed
    one `canceled`; a candidate is one CI attempt (generation = batch version); an admission is one
    member row with its input's approval evidence."""

    def __init__(self, controller, *, store=None) -> None:
        self.controller = controller
        self._store = store
        self._inputs_cache = None

    @property
    def store(self):
        return self._store if self._store is not None else self.controller.store

    def repository(self, repo_id: int) -> str | None:
        return self.controller.repository if repo_id == 1 else None

    def started_at(self) -> float:
        return float(getattr(self.controller, "started_at", 0.0) or 0.0)

    def _branch(self) -> str:
        return str(getattr(self.controller, "canonical_branch", "") or "main")

    def _serves(self, repo: str, base: str) -> bool:
        return repo == self.controller.repository and base == self._branch()

    # -- members and inputs

    def _inputs_by_id(self) -> dict[int, dict]:
        if self._store is None:
            return {row["id"]: row for row in self.store.rows("inputs", {"repository": self.controller.repository})}
        if self._inputs_cache is None:
            self._inputs_cache = {
                row["id"]: row for row in self.store.rows("inputs", {"repository": self.controller.repository})
            }
        return self._inputs_cache

    def _batches(self):
        return self.store.rows("batches", {"repository": self.controller.repository}, order="id")

    def _member_view(self, member: dict, inputs: dict[int, dict]) -> MemberView:
        source = inputs.get(member["input_id"]) or {}
        evidence = _loads(source.get("evidence"), {})
        scope = None
        admin = _admin_scope(evidence, member["accepted_head"])
        if admin is not None:
            scope = {
                "actor_id": admin["actor_id"],
                "head_sha": member["accepted_head"],
                "merge_base_sha": admin["merge_base_sha"],
            }
        return MemberView(
            pr=int(member["number"]),
            head_sha=str(member["accepted_head"]),
            reviewer=str(source.get("reviewer") or evidence.get("actor_login") or ""),
            admitted_at=_micro(source.get("approved_at")),
            admission_id=int(member["id"]),
            priority=int(source.get("priority") or 0),
            labels=tuple(evidence.get("labels") or ()),
            labels_observed_at=int(float(source.get("approved_at") or 0)),
            scope_approval=scope,
            single=bool(evidence.get("single")),
            retry_reason=None,
        )

    def _members(self, batch_id: int, inputs: dict[int, dict]) -> tuple[MemberView, ...]:
        rows = self.store.rows("members", {"batch_id": batch_id, "removed": 0}, order="position")
        from tauceti_queue.mixed_identity import SourceNumber

        return tuple(self._member_view(m, inputs) for m in rows if not isinstance(m["number"], SourceNumber))

    # -- batches

    def _attempts(self, batch_id: int) -> list[dict]:
        return self.store.rows("ci_attempts", {"batch_id": batch_id}, order="id")

    def _batch_view(self, row: dict, inputs: dict[int, dict]) -> BatchView:
        attempts = [
            a
            for a in self._attempts(row["id"])
            if a["batch_version"] == row["version"]
            and a.get("dispatch_state", "legacy") not in {"prepared", "rejected"}
            # An unadopted early attempt describes the open batch's prepared tip, never a head's.
            and (row["state"] == "open" or a.get("early") != 1)
        ]
        latest = attempts[-1] if attempts else None
        state = BATCH_STATES.get(row["state"], row["state"])
        if (
            row["state"] == "head"
            and latest is not None
            and latest.get("outcome") == "pending"
            and latest.get("dispatch_state") != "prepared"
        ):
            state = "running"
        sealed = bool(row["sealed"])
        head_sha, base_sha = (row["tip"], row["base"]) if sealed else (None, None)
        if (
            row["state"] == "open"
            and sealed
            and latest is not None
            and latest.get("early") == 1
            and latest.get("outcome") == "pending"
            and latest.get("cancelled_at") is None
        ):
            # Decisions 199 B and 200: the next batch's trusted run of its prepared tip on the head's
            # tip, sent before it is the head. pr-build resolves and revalidates it here, so the batch
            # is `running` with exactly that tip and base, and stops being so once it is cancelled.
            state, head_sha, base_sha = "running", latest["head_sha"], latest["base_sha"]
        attestation = None
        if state == "running" and latest is not None and latest.get("dispatch_kind") == "attested":
            stored = row.get("pre_rebase_attestation") if latest.get("early") == 1 else row.get("attestation")
            note = _loads(stored, {})
            problem = getattr(self.controller, "_attestation_problem", None)
            counts = problem is None or problem(stored, head_sha, int(row["id"])) is None
            if counts and isinstance(note, dict) and note.get("tip") == head_sha and note.get("tree"):
                attestation = {"tip": note["tip"], "tree": note["tree"], "policy_commit": note.get("policy_commit")}
        generation = None
        if latest is not None:
            generation = int(latest["batch_version"] if latest.get("generation") is None else latest["generation"])
        return BatchView(
            id=int(row["id"]),
            base=self._branch(),
            state=state,
            sealed=sealed,
            head_sha=head_sha,
            base_sha=base_sha,
            members=self._members(row["id"], inputs),
            candidate_id=int(latest["id"]) if latest else None,
            generation=generation,
            staging_ref=self.controller.staging_candidate_ref(int(latest["id"]), generation)
            if latest and hasattr(self.controller, "staging_candidate_ref")
            else None,
            attestation=attestation,
            promotion_failures=int(row.get("promotion_failures") or 0),
        )

    def active_batches(self, repo: str, base: str) -> Sequence[BatchView]:
        if not self._serves(repo, base):
            return []
        inputs = self._inputs_by_id()
        rows = [r for r in self._batches() if r["state"] in ("open", "head")]
        rows.sort(key=lambda r: r["id"], reverse=True)
        return [self._batch_view(r, inputs) for r in rows]

    def batch(self, repo: str, batch_id: int) -> BatchView | None:
        if repo != self.controller.repository:
            return None
        row = self.store.row("batches", {"id": batch_id, "repository": repo})
        return self._batch_view(row, self._inputs_by_id()) if row else None

    def outcomes(self, repo: str, base: str) -> Sequence[OutcomeView]:
        if not self._serves(repo, base):
            return []
        batches = {b["id"]: b for b in self._batches()}
        rows = self.store.rows("members", None, order="id DESC", limit=5000)
        inputs = self._inputs_by_id()
        out = []
        attempts_by_batch = {}
        from tauceti_queue.mixed_identity import SourceNumber

        for member in rows:
            if isinstance(member["number"], SourceNumber):
                continue
            batch = batches.get(member["batch_id"])
            if batch is None:
                continue
            state = BATCH_STATES.get(batch["state"], batch["state"])
            if member["removed"]:
                state = "canceled"
            elif batch["state"] == "head":
                if batch["id"] not in attempts_by_batch:
                    attempts_by_batch[batch["id"]] = self._attempts(batch["id"])
                attempts = attempts_by_batch[batch["id"]]
                state = "running" if attempts and attempts[-1].get("outcome") == "pending" else "waiting"
            source = inputs.get(member["input_id"]) or {}
            if source.get("state") == "inserted" and source.get("batch_id") not in (None, batch["id"]):
                continue  # a slot displaced by the emergency lane: the owning batch reports the PR
            if batch["state"] == "landed" and (
                member["withdrawn"] or (source.get("state") == "cancelled" and not source.get("landed_sha"))
            ):
                state = "canceled"
            if source.get("state") == "landed" and batch["state"] != "landed":
                continue
            out.append(OutcomeView(int(member["number"]), str(member["accepted_head"]), int(batch["id"]), state))
        out.sort(key=lambda o: o.batch_id, reverse=True)
        return out

    def scope_approvals(self, repo: str) -> Sequence[dict]:
        if repo != self.controller.repository:
            return []
        approvals = []
        from tauceti_queue.mixed_identity import SourceNumber

        for row in self.store.rows("inputs", {"repository": repo}, order="id"):
            if isinstance(row["number"], SourceNumber):
                continue
            if row["state"] not in ("waiting", "reserved", "inserted"):
                continue
            admin = _admin_scope(_loads(row.get("evidence"), {}), row["head_sha"])
            if admin is not None:
                approvals.append(
                    {
                        "pr": int(row["number"]),
                        "actor_id": int(admin["actor_id"]),
                        "head_sha": str(row["head_sha"]),
                        "merge_base_sha": str(admin["merge_base_sha"]),
                    }
                )
        return approvals

    # -- candidates and admissions

    def _events(self, batch_id: int, attempt: dict) -> tuple[EventView, ...]:
        entries = self.store.rows("journal", {"batch_id": batch_id}, order="id")
        events = []
        for entry in entries:
            detail = _loads(entry.get("detail"), {})
            if detail.get("attempt_id") not in (None, attempt["id"]):
                continue
            events.append(
                EventView(int(entry["id"]), str(entry["kind"]), "queue.controller", _micro(entry["at"]), detail)
            )
        return tuple(events)

    def _promotion_receipt(self, batch: dict, attempt: dict, promotions: list[dict]) -> tuple[EventView, ...]:
        """Translate recorded main push/recovery results, never CI success, into Bors receipts."""
        if batch["landed_how"] != "promoted" or batch["tip"] != attempt["head_sha"]:
            return ()
        for promotion in promotions:
            payload = _loads(promotion["payload"], {})
            if (
                payload.get("batch_id") != batch["id"]
                or payload.get("attempt_id") != attempt["id"]
                or payload.get("tip") != attempt["head_sha"]
                or payload.get("expected_parent") != attempt["base_sha"]
                or payload.get("version") != attempt["batch_version"]
                or promotion["result"] not in ("fast-forwarded", "already-visible")
            ):
                continue
            landing = self.store.row("journal", {"batch_id": batch["id"], "kind": "landed"}, order="id DESC")
            detail = _loads(landing.get("detail"), {}) if landing else {}
            if detail.get("tip") != attempt["head_sha"] or detail.get("how") != "promoted":
                return ()
            receipt = {"base": self._branch(), "base_sha": attempt["base_sha"], "commit": attempt["head_sha"]}
            source = (
                "github.base_push_response" if promotion["result"] == "fast-forwarded" else "github.base_recovery_read"
            )
            return (
                EventView(
                    int(landing["id"]), "constructed", "queue.controller", _micro(attempt["dispatched_at"]), receipt
                ),
                EventView(int(landing["id"]), "promoted", source, _micro(landing["at"]), receipt),
            )
        return ()

    def candidates(self, repo: str, base: str, batch_id: int | None, *, promoted: bool) -> Sequence[CandidateView]:
        if not self._serves(repo, base):
            return []
        inputs = self._inputs_by_id()
        batches = {b["id"]: b for b in self._batches()}
        where = {"batch_id": batch_id} if batch_id is not None else None
        if promoted:
            clause = " AND b.id=?" if batch_id is not None else ""
            params = (batch_id, CANDIDATE_LIMIT) if batch_id is not None else (CANDIDATE_LIMIT,)
            rows = self.store.query(
                "SELECT a.* FROM ci_attempts a JOIN batches b ON b.id=a.batch_id "
                "WHERE b.state='landed' AND b.tip=a.head_sha" + clause + " ORDER BY a.id DESC LIMIT ?",
                params,
            )
        else:
            rows = self.store.rows("ci_attempts", where, order="id DESC", limit=CANDIDATE_LIMIT)
        promotions = self.store.rows("outbox", {"kind": "promote", "state": "done"}) if promoted else []
        out = []
        for attempt in rows:
            batch = batches.get(attempt["batch_id"])
            if batch is None or (promoted and batch["state"] != "landed"):
                continue
            events = (
                self._promotion_receipt(batch, attempt, promotions)
                if promoted
                else self._events(attempt["batch_id"], attempt)
            )
            if promoted and not events:
                continue
            members = self._members(attempt["batch_id"], inputs)
            if promoted:
                landing = self.store.row("journal", {"batch_id": batch["id"], "kind": "landed"}, order="id DESC")
                accepted = _loads(landing.get("detail"), {}).get("members", [])
                members = tuple(member for member in members if member.pr in accepted)
            previous = self.store.rows("ci_attempts", {"batch_id": attempt["batch_id"]}, order="id")
            earlier = [a["id"] for a in previous if a["id"] < attempt["id"]]
            out.append(
                CandidateView(
                    id=int(attempt["id"]),
                    batch_id=int(attempt["batch_id"]),
                    generation=int(attempt["batch_version"]),
                    base=self._branch(),
                    base_sha=str(attempt["base_sha"]),
                    members=members,
                    observed_at=_micro(attempt["dispatched_at"]),
                    events=events,
                    previous_generation_id=earlier[-1] if earlier else None,
                    runner_assigned_at=_micro(attempt["run_created_at"]) if attempt.get("run_created_at") else None,
                    runner_started_at=_micro(attempt["run_started_at"]) if attempt.get("run_started_at") else None,
                    runner_finished_at=_micro(attempt["run_completed_at"]) if attempt.get("run_completed_at") else None,
                )
            )
        return out

    def admissions(self, repo: str, base: str, batch_id: int | None) -> Sequence[AdmissionView]:
        if not self._serves(repo, base):
            return []
        inputs = self._inputs_by_id()
        where = {"batch_id": batch_id} if batch_id is not None else None
        rows = self.store.rows("members", where, order="id DESC", limit=ADMISSION_LIMIT)
        return [
            AdmissionView(int(m["id"]), int(m["batch_id"]), _micro(m["added_at"]), self._member_view(m, inputs), base)
            for m in rows
            if not m.get("source_identity")
        ]


def _loads(text, default):
    if not text:
        return default
    try:
        value = json.loads(text) if isinstance(text, str) else text
    except ValueError:
        return default
    return value if isinstance(value, type(default)) else default


def _admin_scope(evidence: dict, head_sha: str) -> dict | None:
    """The admin approval Bors's scope check accepts for `head_sha`: the original evidence when an admin
    gave it, else a later admin re-approval of the same head (`evidence.admin_reapproval`)."""
    if evidence.get("admin") and evidence.get("merge_base_sha") and evidence.get("actor_id"):
        return evidence
    again = evidence.get("admin_reapproval")
    if isinstance(again, dict) and again.get("merge_base_sha") and again.get("actor_id"):
        if again.get("head_sha") == head_sha:
            return again
    return None
