# Loop termination: repair, infrastructure backoff, stalled repair and notifications

A failing head is repaired by agents however often it fails, and while its repair keeps making
progress (adopted results or checkpoints) the queue never withdraws, bisects, evicts or holds a member of it on its own: there is no
eviction cap on failures and no human in the repair loop. It does notice a repair that keeps
producing the same result, slows its retries and alerts ("Stalled repair" below), but it never stops
repairing. There are two exceptions. One is a head whose repair keeps giving its task back, or keeps submitting
results the queue rejects, with nothing adopted in between: the controller ejects an emergency head ("Ejecting a stalled emergency head" below) and, only
while `stalled_head_eject_ordinary` is on (it is off by default), pulls the blocking member out of
an ordinary one, or requeues the whole batch once when no one member is to blame ("Pulling a
stalled ordinary head" below). The other is a PR the controller itself sent through the emergency
lane: an automatic Mathlib bump is withdrawn at its time cap, progress or not ("Automatic bump time cap" below).

## Repair

Every source failure of the head becomes a `repair` task with the exact findings, including any
member attribution CI reported (`source_pr`) and any member review-size policy rejection. When the
task is adopted the head is dispatched again; if it fails again, whether with the same findings or
new ones, it becomes a new repair task. An adopted repair that leaves the head's tree as it was is
dispatched again too. A repair or rebase-conflict task that workers give back without a result stays
open for the next claim.

The one way a member leaves the head without landing, short of an operator's command, is the repair
agent's own judgment: it may leave out a member it cannot repair by reducing its contribution to an
empty commit and saying why. The queue then withdraws that member at adoption
(`member-reduced-to-empty`, `member-withdrawn-empty`, input reason `empty-commit`) and tells its
author ([`reject-empty-commits.md`](reject-empty-commits.md)); a `no_repair` member the agent empties
is withdrawn as `problem-anticipated`. Every member of a control-file lane head is `no_repair`
([mixed-sources.md](mixed-sources.md), "The control-file lane"), so a repair there can only empty
the culprit.

A member review-size policy rejection measured on the member's own commit in the batch chain (the
record's `measured` is `batch-commit`) can be repaired by splitting the member's change inside the
batch (for example a too-long new file into smaller files), which the repair worker checks locally
before it submits. A rejection measured on the member's accepted head (`accepted-head`, or a record
without `measured` from an older TauCetiTools) goes to repair like any other failure; the agent can
only satisfy it by emptying the member.

Operators keep their explicit commands: `bors r-`, `gerat eject` ("Pulling a stalled ordinary head"
below), the admin endpoints `rebuild-head`, `retry-ci` and `/admin/evict-native`
([mixed-sources.md](mixed-sources.md)), and the emergency lane. A head that cannot make
progress is pulled by an operator agent at once ("Pulling a stalled head" below).

### Earlier state

Before 2026-11-20 a recurring failure fingerprint, a fruitless-claim count, a source-failure round
count, a policy rejection on an accepted head, or an adopted repair that left the tree unchanged
escalated the head: the controller withdrew the members the failure named or attribution found, held
on a broken base, bisected, withdrew the last member, or dissolved the head. That machinery and its
settings (`failure_repeat_limit`, `repair_fruitless_claim_limit`, `source_failure_round_limit`,
`policy_rejection_withdraw`, `attribution_max_members`) are gone. What it left behind still loads:
the `failures` table and its rows are kept as history and no longer written; inputs cancelled as
`queue-withdrawn` are re-admitted by a new approval as before; earlier records in
`state:escalations` stay on the status page until they age out; and a `state:escalation_hold` is no
longer read, so a head held before the change is repaired again at once. A stored value of a removed
setting is ignored. The configuration file never accepted these settings.

## Pulling a stalled head

The queue repairs a failing head however long that takes, so a head whose repair cannot succeed
blocks every PR behind it until someone takes it out. On 8 and 9 Dec 2026 the Mathlib bump
https://github.com/TauCetiProject/TauCeti/pull/54880 was the emergency batch 1585 at the head. Its
CI attempt 597 failed without building (the identity feed timed out), was taken for a source
failure, and its repair task 2165 was claimed about 48 times in 18 hours without a submission.
Nothing landed for 26 hours, until an operator ran `gerat emergency-` and `gerat r-` on the PR.

"I want it to be really clear that this can't happen again, and you absolutely have permission to pull a PR if everything is otherwise stalled." (Kim, 9 Dec 2026)

**When.** The head cannot make progress, and nothing has landed for over an hour with no head CI run
in progress. Signs that it cannot make progress:

- its repair (or rebase-conflict) task is claimed again and again without a submission: the
  task's `claims` rising in `tauceti-queue status --json` while its `submissions` stay the same;
- a failed head that nobody will retry: a repair no worker can claim, or an infrastructure failure
  that fails the same way on every retry and needs a fix first;
- an emergency batch that is not progressing towards landing.

The `repair-stalled` and `head-no-progress` alerts are prompts to look, not the decision: they can
fire during a repair that is still working. It is not a stall while a CI dispatch is queued or not
yet resolved, a passed run is waiting for its verdicts to be bound, the next infrastructure retry is
still scheduled after a failure that need not repeat, or the repair is making progress (an adopted
result, or a checkpoint whose tip or findings changed). Rising `submissions` alone is not progress:
rejected results count there too, and repeated checkpoints with the same tip and findings are the
loop "Stalled repair" below describes.

**What.** Any operator agent pulls the blocking PR at once, without asking first; this includes
posting the command comments without a draft. Read `tauceti-queue status --json` again immediately
before each command, and use only a live answer (a document with `snapshot: true` is a stale copy
served while a tick holds the lock; read again). Take the PR from the head itself (`head.members`),
not from another field. Before `emergency-`, check that the head's batch id, version and open task
are the ones you examined, with no CI attempt queued, running or passed since; after it, the batch
is gone, so step 3 checks the PR's input instead. Neither command checks what you saw: the
controller acts on the state it finds when it processes the command. After each command, read the
journal for that batch and input; if a result was adopted, a CI attempt dispatched or a new
approval recorded between your last read and the command, say so in the report, so that Kim can
restore it with `gerat r+` or a new emergency request.

1. Keep the repair work. Record `head.retained_ref` and the SHA it names, and the open task's
   recorded submission refs (`refs/tauceti-queue/batches/<batch>/submissions/<sha>`, present only for
   results the controller received). A worker pushes its claim's `submission_ref` before it reports
   the result, so a crash can leave the newest result there with no submission record: check the
   worker's log for the ref and the SHA it pushed. A worker's `refs/tauceti-queue/task/<id>/attempt-<n>` exists only
   in that worker's clone and may never have been written; if it holds a result worth keeping,
   publish it to a ref in the content repository first. Check that a ref exists remotely before
   naming it. A retained tip is a whole batch chain and may hold other PRs' changes or a rejected
   result. Publish what is worth keeping to a separate ref and name it in a comment on the PR, so its
   author does not start again. Do not push to the PR's branch before step 3: a new revision can be
   approved afresh and the `r-` would then withdraw that approval instead.
2. If the head is an emergency batch (`head.emergency` is true and `head.id` is
   `status.emergency.batch.batch_id`; an emergency batch waiting behind an ordinary head is not the
   one stalled), comment `gerat emergency-` on its PR (or run
   `uv run tauceti-queue emergency cancel <source repository> <pr>`, with `TauCetiProject/TauCeti` for
   a GitHub PR and the qualified source repository for a Forgejo one). It needs a repository admin. It
   ends the emergency batch: its member goes back where it was before (which may be a slot in a sealed
   ordinary batch), and its tasks, claims and runs are retired; the approval stays. Confirm the batch
   ended before the next step: the comment reply says the emergency request was withdrawn (the CLI
   returns `cancelled: true`), and the journal has `emergency-ended` with `cause=cancelled` for that
   batch. A refusal `promotion-pending` means the batch is about to land: leave it, unless promotion
   keeps failing (a `promotion-refused` journal entry, or the pending `promote` outbox entry retrying
   with an error and the `promotion_failures` counter rising), which goes to Kim without
   an `r-`.
3. Check that the PR's input still carries the approval of the stalled revision (the same head SHA)
   and is waiting or in an open, unsealed batch; a fresh approval or a sealed batch goes to Kim
   instead. Then comment `gerat r-` (or `bors r-`) on the blocking PR. It withdraws the approval of a
   waiting PR and takes a member out of an open, unsealed batch. Confirm the withdrawal from the
   `withdrawn` journal entry and the input's state (the comment reply can be turned off). If it is refused (the PR went back into a sealed batch, or the batch is
   claimed or cannot be replayed without it), report that and the PR's current batch to Kim. A new
   `gerat r+` brings the PR back once the problem is fixed.
4. Report to Kim: the PR, the batch and task, how long nothing landed, what was kept and where, and
   whether each command took effect.

**An ordinary head.** A stalled ordinary head is pulled at once too, without asking. Keep the
repair work as in step 1, then take out the PR that blocks the head: the member of `head.members`
that the head's failure, or its repair's findings, name.

- Once the controller runs a revision with `gerat eject`
  (https://github.com/TauCetiProject/TauCetiWorker/pull/1248 "feat: pull the member that blocks an
  ordinary head"; `services/queue/release.sh status` shows the controller's revision), comment
  `gerat eject` (or `bors eject`) on the blocking PR. It needs a repository admin. It ends the head
  batch, the other members wait again with their approvals, and the PR's approval is withdrawn as
  `r-` would withdraw it. Confirm it from the `head-pulled` journal entry and the input's state.
- Until then, comment `gerat r-` (or `bors r-`) on the blocking PR. The controller may refuse it for
  a member of a sealed batch (it answers that the PR is a member and journals `withdrawal-refused`,
  why `sealed`); check the journal for which happened.

Then report to Kim as in step 4: the PR, the batch and task, how long nothing landed, what was kept
and where, the command you posted and whether it took effect, with the evidence above if it was
refused.

## Infrastructure failures

Infrastructure failures of one head version are re-dispatched with short backoff
(`infrastructure_retry_backoff_seconds`) up to `infrastructure_failure_limit` times (default 5; proven
non-sends are not counted). Then the queue backs off automatically: the next re-dispatch comes
`automatic_retry_seconds` (default 30 minutes) after the last failure, and each further one waits
twice as long, up to `automatic_retry_max_seconds` (default 4 hours), indefinitely. The backoff is one
episode (`state:infrastructure_backoff`) across head versions: a rebase onto a moved base dispatches
the new version at once, but its infrastructure failures keep backing off. The episode ends when a run
completes on source, passing or failing; an operator's `retry-ci` still dispatches at once.

The operator gets one direct message when the backoff starts and one on recovery, never one per
retry. While it lasts the status page shows an alert and `loop_termination.infrastructure_backoff`
(start, retries).

## Stalled repair

A repair checkpoint (a claim that ends with the chain retained for the next claim, because the
build passed and only audit or lint findings remain) does not change the head, so a task can
checkpoint forever without progress. Batch 465's repair task 1415 did: 47 claims over about 12
hours retained tip `cc0e44e2` with the same lint driver failure, which no source change could fix,
and every agent session wrote that a human had to intervene (the operator's batch 465 postmortem,
ref-143).

**Detection.** Each checkpoint has a failure signature (`tauceti_queue/repair_stall.py`): its tip
and its findings, each reduced to the failing check (kind and check name), where it points (module
or file) and its message with commit hashes, temporary paths, numbers and spacing removed, in any
order. When the task's last `repair_stall_checkpoints` (default 3) checkpoints have the same
signature, the task is stalled. The worker and TauCetiTools revisions are not part of the signature:
new code that fails the same way has not made progress either.

**On a stall** the controller:

- journals `escalated` (action `repair-stalled`) and raises one progress alert (below) naming the
  task, its tip and its findings. It reports the stall as it is and does not quote the agent's
  last message;
- shows the stall among the status `alerts` (`repair stalled: batch B repair task T retained tip ...
  since <AEDT time>; next claim at <AEDT time>`), in `loop_termination.repair_stalls`
  and in the head's `repair_stall`, and publishes a `repair_stalled` condition (its start and batch
  only) that `tauceti-fleet status` shows. The head's `task_unclaimed` alert is suppressed while the
  task waits on purpose;
- offers the task again only after `repair_stall_retry_seconds` (30 minutes), and after each further
  identical checkpoint waits twice as long, up to `repair_stall_retry_max_seconds` (4 hours), with a
  `repair-stall-backoff` journal entry each time. It never stops offering it.

**Releases with the same error.** A worker that fails before it can submit gives the claim back
(`released`, with a reason and its error) and never checkpoints, so the rule above does not see it.
Batch 506's repair task 1521 was given back 332 times in 7 hours as `artifacts_unavailable` with
`KeyError: 'members'` from the worker's prompt composition, and nobody was told until the head
alert three hours in, which was journal-only. So when a task's last `repair_stall_releases` (default
4) releases since its last submission have the same reason and the same error (normalized like a
finding's message: `repair_stall.release_signature`; the run is kept per task in `state:repair_release_runs`), the task is stalled as well: the controller
journals `escalated` (`repair-stalled`), raises one progress alert quoting the error, and shows the
stall among the status `alerts` (`repair stalled: batch B repair task T given back N times in a row
as REASON with the same error since <AEDT time>; ...`), in `loop_termination.repair_stalls` (with
`source` `releases` and the running count `releases`) and as a `repair_stalled` condition. Releases
as `worker-stopped` or `inference_unavailable` neither count nor break the run. The task is not
backed off: the worker already paces its releases, and a fixed worker must get it at once. The stall
ends, with one `repair-stall-ended` message, at a release with another reason or error, at a
checkpoint, or when the task leaves the open state. With releases about two minutes apart the alert
comes within about ten minutes of the first failure; with the worker's longest pacing (ten minutes
between claims) within about half an hour.

**Resuming.** The stall ends, with one `repair-stall-ended` progress message, when the inputs
change: a checkpoint with another signature (another tip or other findings), or the task leaving
the open state (adopted, or replaced by a new batch version, a new base or new members). A worker
whose revision has not produced one of the stalled checkpoints (it sends `revision` with its claim)
is offered the task at once, so installing a fix does not wait for the backoff
(`repair-stall-claimed`, reason `new-worker-revision`). A TauCetiTools change takes effect at the
next claim the backoff allows.

**A head without progress.** Independently, once the head's version, tip, base, current CI attempt
(and its outcome) and open task have all stayed the same for `head_progress_alert_seconds` (3
hours), the controller journals `head-no-progress`, raises one progress alert naming the stage (and
the stalled task, if there is one) and publishes a `head_no_progress`
condition. Claims of the same task are not progress. When any of those change, it sends one
`head-progress-resumed` message. After a controller restart the clock starts at the first pass.

**Ejecting a stalled emergency head.** On 8 and 9 Dec 2026 the Mathlib bump
https://github.com/TauCetiProject/TauCeti/pull/54880 was emergency batch 1585 at the head. Its CI
attempt 597 failed before building (an identity feed timeout) and was taken for a source failure;
its repair task 2165 found nothing to fix, was given back as `agent_failed` about 48 times in 18
hours, and nothing landed for 26 hours until an operator ran `gerat emergency-` and `gerat r-`. An
emergency batch is one PR an admin forced to the front, so the controller now does the same itself
(`Controller._eject_stalled_head`):

- **When.** The head is an emergency batch and its open `repair` or `rebase_conflict` task has been
  given back, or had a result rejected, `stalled_head_eject_releases` (6) times since the claim of
  its last adopted result or checkpoint (or since the task was created), or has gone
  `stalled_head_eject_seconds` (3 hours) since then with at least 3 such events. Each claim counts
  once. An adopted result or a checkpoint starts the count again, so a repair that makes progress is
  never ejected; a repair that keeps submitting results the queue rejects (`invalid-chain`,
  `no-repair-edited`, ...) is a loop like one that keeps giving the task back. Releases as
  `worker-stopped`, `inference_unavailable`, `prepared_clean` or `superseded` do not count, so a
  head that workers could not try (stopped workers, an inference outage) is not ejected by the clock
  alone.
- **Crash loops keep the approval.** An event is the agent's judgement when it is a release as
  `agent_failed` whose error is not a worker exception (`<ExceptionClass>: <message>`, as batch
  506's `KeyError: 'members'`, which the worker also reports as `agent_failed`, or any
  `<CamelCaseName>: ...` such as `SandboxUnavailable`), a timeout (also a verification build killed
  at its limit, exit 124), a process that did not finish normally (killed by a signal, not launched,
  an incomplete child cleanup: exit -N, 70, 126, 127, 137, 143), or a delivery retry whose worktree
  is gone
  (`STALLED_HEAD_CRASH`, matched on the `released` journal entry), or a result rejected for its own
  content. A claim that submitted a rejected result and was then given back as a crash counts as a
  crash; one whose lease expired after the rejection is still the agent's judgement. Every other counted event is a crash or infrastructure event: another release reason
  (`artifacts_unavailable`, `agent_launch_failed`, `expired`, ...) or a rejection that says nothing
  about the result (`claim-expired`, `claim-superseded`, `version-mismatch`, `policy-changed`,
  `scope-unavailable`, `not-authorized`, `tip-unavailable`). If any event of the stall is one, the
  emergency batch still ends as below, but the PR's approval is not withdrawn: it waits again as an
  ordinary PR, and the message quotes the crash errors.
- **Waiting for the claim.** Once due, the task is no longer offered; a claim not yet released (live,
  or past its lease and released as `expired` by the next pass) is waited for, and the head is not
  ejected while it is about to land (a pending promotion, or a passed attempt for its exact tip on a
  base that is still `main`; a pass whose promotion `main` refused no longer counts).
  A speculative repair that runs alongside the head's own staging run (a parallel check or a
  predicted repair) is never counted: staging still decides; once staging's failure turns it into
  the repair, only its claims after that conversion count. Evidence against an earlier `main` (a repair
  of a head whose base `main` has left, a rebase conflict onto an earlier `main`) is not acted on:
  the head is rebased first.
- **What.** As `gerat emergency-`: the emergency batch ends (`emergency-ended`, cause `stalled`), its
  member goes back where it was, and its tasks, claims and runs are retired. Then as `gerat r-`,
  unless the stall held a crash (above): the PR's approval is withdrawn (input `cancelled`, reason `unapproved`, actor
  `controller:stalled-head`); a new `r+` brings it back. A PR that went back to an ordinary batch
  that is sealed or claimed stays there, and the message says so.
- **The repair work is kept.** The batch ref (`refs/tauceti-queue/batches/<id>/v<version>`) and the
  task's latest retained submissions stay in the content repository; the queue never deletes them.
  The message and the PR comment name them.
- **Record.** The ejection is written to `state:stalled_head_eject` and journaled
  (`stalled-head-eject`) before any step, so a pass cut short is finished by the next one, before
  that pass places any waiting PR. The withdrawal applies only to the input the record names: a PR
  approved again in between keeps its new approval. A record whose batch landed, or was rebuilt at
  another version, or whose stall no longer holds when a later pass resumes it (`main` moved, the task
  changed), before the batch was ended is closed without acting (`stalled-head-eject-abandoned`),
  and a withdrawal the controller refuses (a Forgejo PR while native admission is off) is reported,
  not retried. A withdrawn PR's membership label (`bors-staging`) is removed. Then one
  escalation `stalled-head-ejected` (a status alert for `escalation_alert_seconds` and a direct
  message to the operator, naming the batch, task, rule, release reasons and kept refs), one comment
  on the PR, and the counter `stalled_head_ejections`.

**Pulling a stalled ordinary head.** `gerat r-` cannot take a member out of a sealed head
(`withdraw_by_command` refuses it as `sealed`), so before this an ordinary head whose repair could
make no progress because of one member held the queue until an operator rebuilt state by hand.
There are now two ways out, both through `Controller._finish_head_pull`:

- **`gerat eject`**, posted by a repository admin on the PR that blocks the head
  (`Controller.eject_from_head`). The head batch ends: its open tasks are superseded, any live claim
  is released (`superseded`), its pre-rebases are discarded, and a cancel intent is written for its
  runs. Its other members wait again at their original age (approval time), with their approvals
  kept, and form the next batches as any waiting PR does. The PR itself is withdrawn as `gerat r-`
  would (input `cancelled`, reason `unapproved`, the admin as actor); a new `r+` brings it back. The
  reply names the kept refs (below). Refused when the PR is not a member of the head (`gerat r-`
  takes a PR out of an open batch that is not sealed), when the head is an emergency batch (use
  `gerat emergency-` and `gerat r-`), while the head is about to land, and while an earlier ejection
  is still being finished. Journaled `head-pull` and `head-pulled`; the counter `head_pulls`.
- **Automatically**, while `stalled_head_eject_ordinary` is on (off by default until the
  attribution follow-ups in https://github.com/TauCetiProject/TauCetiWorker/issues/1250 are addressed: infrastructure
  findings stripped on the CI path, and a checkpoint's findings overriding the CI findings), under the emergency rule
  above: the same thresholds, the same uncounted releases, the same wait for a live claim and for a
  head about to land. The stalled task's findings decide what happens (`_stalled_member`). They are
  the findings of its latest checkpoint, else the task's own diagnostics (the CI findings, or the
  rebase conflict). A member is pulled only when every counted event of the stall (a release or a rejected
  result) was the agent's judgement (above, "Crash loops keep the approval"): a stall with any
  worker crash, timeout or infrastructure event is treated as one no member explains, so a worker bug never withdraws a PR.
  When every finding that says what failed names the same single member, that member is pulled exactly as `gerat eject` would pull it (actor `controller:stalled-head`): a
  rebase conflict names its PR (only when the conflict is against the current `main` and that PR is
  the last member in the chain, since a later member may be the one still conflicting), a review-size
  policy rejection of a GitHub PR names the GitHub member with that number and that accepted head
  (one of a Forgejo PR names no member), and any other finding
  names the member whose commit is the only one in the batch changing the finding's module file
  (only when the findings are the CI findings or a checkpoint at the head's own tip: a checkpoint
  whose chain rewrote the members' commits names no member by file). A checkpoint holding the
  worker's maximum of 20 findings may hide others, so it names no member. One
  escalation `stalled-head-member-pulled` and one comment on the PR follow. When the findings name no
  member or several (an infrastructure finding, an unlocated one, a module no member changes or
  several change, findings that point at different members, or a crash in the stall), no member is
  withdrawn: the batch ends
  with every member waiting again, and the operator gets one escalation `stalled-head-requeued`
  naming the stall and why no member was named; each requeued PR is added to
  `state:stalled_head_requeued` with the batch that requeued it, and kept there while it is live. If a later head holding any of those PRs stalls in a way no one
  member explains, it is not requeued again: it stays the head, its repair goes on, and the operator
  gets one `stalled-head-not-requeued` escalation saying which PRs came back, so that `gerat eject`
  on the blocking one can pull it.

In both cases the batch ref and the open task's latest retained submissions are kept and named, as
for an emergency head, and the steps are recorded in `state:stalled_head_eject` first, so a pass cut
short is finished by the next one, before it places any waiting PR. The pulled PR is withdrawn
before the cancellation of the batch's runs, and only the input the record names: a PR approved
again in between keeps its new approval. The cancellation of the batch's runs comes last, after the
record is closed. `gerat eject` is also refused while the head's tip is already on the fetched
`main` or a landing of it is being recorded.

This does not bring back the machinery removed on 2026-11-20 (Earlier state, above). That machinery
fired on failures the repair was still working on (a repeated failure fingerprint, a count of
source failure rounds, a policy rejection, an adopted repair that changed nothing) and answered them
by guessing culprits through attribution, bisecting the batch and withdrawing members; on 18 Nov the
fruitless-claim limit alone sent 270 of batch 453's 540 members back to waiting. Here a head whose
repair still makes progress (an adopted result or a checkpoint) is never touched; the trigger is a
repair that keeps giving the task back or keeps submitting results the queue rejects, with nothing
adopted in between. At most one PR is withdrawn, only one the
failure itself names, and only when the agent itself kept giving up on it, never on a worker crash or
an infrastructure failure; there is no attribution search and no bisection, and the rest of the
batch keeps its approvals and simply waits again. A stall nobody can attribute requeues a PR once at
most and is then left to the operator.

**Where progress alerts go.** They use their own outbox kind, `progress-alert`, never the
escalation direct messages. Their target is the Zulip configuration that
`TAUCETI_QUEUE_PROGRESS_ALERT_ZULIP_CONFIG` in `~/.config/tauceti-queue/environment` names: the
format of TauCetiFleet's `tauceti-fleet fleet-alert --zulip-config` (mode 0600; `stream` and
`topic`, or `recipient_id`), so one file chosen by decision 135 serves both. Unset, the entry
completes as `journal-only` and the whole message is written to the service log (`journalctl
--user -u tauceti-queue`), as the fleet alert does without its configuration.

## Alerts and notifications

The start of an infrastructure backoff and its recovery (the recovery is a message and a journal
entry, not an alert):

- appears among the status page's `alerts` for `escalation_alert_seconds` (default one day), and in
  `status.escalations` (the last ten);
- is sent once as a Zulip direct message through the outbox (kind `notify`, key `notify:<identity>`),
  retried with the outbox's backoff until delivered. Each message carries an alert ID; a retry after
  a lost reply first looks for that ID among the bot's recent messages to the recipient, so a
  delivered message is not sent again.

The Zulip client is the security audit's (`tauceti_worker/audit_alerts.py`): HTTPS origins only, no
redirects, bot basic authentication. Every message it posts opens with ":robot: Claude says:" (decision
135), so an automated alert is never mistaken for a person. Configure it by pointing `TAUCETI_QUEUE_ZULIP_CONFIG` in the
service's environment (`~/.config/tauceti-queue/environment`) at a mode-0600 JSON file:

```json
{"site": "https://leanprover.zulipchat.com", "email": "BOT_EMAIL", "api_key": "BOT_API_KEY", "recipient_id": 123}
```

`recipient_id` is the numeric Zulip user ID of the person to notify. The same file format serves
`TAUCETI_SECURITY_AUDIT_ZULIP_CONFIG`, so one bot can serve both. Without the variable, a `notify`
entry completes as `notifier-unconfigured` and only the status alert remains; a file that cannot be
read is itself reported as an alert.

## Automatic bump time cap

An automatic Mathlib bump ([operations.md](operations.md), "Automatic Mathlib bumps") is the
controller's own emergency request, so the controller also bounds it. If it has not landed
`bump_auto_max_seconds` (4 hours) after the controller requested the emergency lane, the next pass
withdraws it exactly as `gerat emergency-` and then `gerat r-` would, with actor
`controller:bump-auto`: `cancel_emergency` ends the emergency batch (its tasks superseded, claims
released, runs cancelled; the evicted head becomes the head again), then the approval is withdrawn,
taking the PR out of any batch it was returned to. The cap is measured from the request, so time
spent waiting for the running head (with `emergency_evict` off) counts. A batch that is already
landing (a passed attempt or a pending promotion) is left to land. The withdrawal is recorded first
(`bump-auto-time-cap` in the journal, `withdrawing` in `state:bump_auto`), so a pass cut short is
finished by the next one.

The repair work is kept: the batch ref (`refs/tauceti-queue/batches/<id>/v<version>`) and the repair
tasks' retained submissions, which the queue does not delete. The controller then:

- sets `bump_auto_blocked`, so no automatic bump starts until an admin sets it back to `false`;
- records one `bump-auto-withdrawn` escalation (status alert and direct message) naming the PR, the
  start time and the kept refs; `status.alerts` also says that automatic bumps are paused;
- posts one `:robot:` comment on the PR with the same facts and how to resume.

An automatic attempt that ends without landing any other way also sets the block, with a
`bump-auto-ended` or `bump-auto-emergency-withdrawn` escalation; the one exception is a textual
conflict with `main` found when its batch is built, before it held the head. The block is written in
the same transaction that ends the attempt, so no crash loses it.

## Stuck PR heads

The hourly CI recovery pass on the queue host (TauCetiTools `services/ci-recovery`) writes the open
PR heads that have neither CI nor a final state three hours after their last push to
`ci_recovery_report` (default `~/.local/state/tauceti-ci-recovery/stuck-heads.json`). The queue reads
that report (`tauceti_queue/stuck_heads.py`):

- `status.stuck_heads` carries its state (`fresh`, `stale` once older than three hours, `missing`,
  `invalid`), the count, the oldest head's age and up to 30 heads; the summary of
  `tauceti-queue status` prints `stuck heads: N, oldest Xh`;
- the public observation publishes one `stuck_head` condition per listed head (with its last push
  time) after a `stuck_heads_observed` condition (and `stuck_heads_partial` after an incomplete
  pass), within its bound of 100 conditions, so `tauceti-fleet status` shows the same line; a
  malformed report is `invalid` and never sends anything;
- once a fresh report's count has stayed above zero for six hours (its `stuck_since`), the status
  gains an alert and the operator gets one Zulip direct message through the outbox, keyed by the
  start of the stuck period (`notify:stuck-heads:<repository>:<stuck_since>`), listing the PRs with
  times in AEDT. A new message needs a new stuck period: a pass that finds no stuck head ends it.

## Settings

| setting | initial | meaning |
| --- | --- | --- |
| `infrastructure_failure_limit` | `5` | counted infrastructure failures of a head version before the automatic backoff; 0: short backoff forever |
| `automatic_retry_seconds` | `1800` | first delay of the infrastructure backoff |
| `automatic_retry_max_seconds` | `14400` | the most that delay doubles to |
| `escalation_alert_seconds` | `86400` | how long an escalation stays among the status alerts |
| `repair_stall_checkpoints` | `3` | identical checkpoints in a row that make a repair task stalled; 0: off |
| `repair_stall_releases` | `4` | identical releases in a row, without a submission, that make a task stalled; 0: off |
| `repair_stall_retry_seconds` | `1800` | first wait before a stalled task is offered again |
| `repair_stall_retry_max_seconds` | `14400` | the most that wait doubles to |
| `head_progress_alert_seconds` | `10800` | how long the head may stay unchanged before its progress alert; 0: off |
| `stalled_head_eject_releases` | `6` | releases or rejected results of an emergency head's open repair task, since its last adopted result or checkpoint, that eject the head; 0: off |
| `stalled_head_eject_seconds` | `10800` | time without an adopted result or checkpoint, with at least 3 releases or rejected results, that ejects an emergency head; 0: off |
| `stalled_head_eject_ordinary` | `false` | apply those two rules to an ordinary head too ("Pulling a stalled ordinary head"); `false`: ordinary heads are only reported, and `gerat eject` pulls their blocking PR by hand |
| `bump_auto_max_seconds` | `14400` | how long an automatic Mathlib bump may take, from its emergency request, before it is withdrawn |
| `bump_auto_blocked` | `false` | set by the controller after an automatic bump is withdrawn or ends without landing (other than a conflict with `main` before it held the head); no automatic bump starts until it is `false` again |
