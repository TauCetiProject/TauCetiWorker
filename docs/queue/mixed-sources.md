# Run one merge queue with GitHub and Forgejo inputs

The queue defaults to GitHub only. `forgejo_mode = "disabled"` does not load the
Forgejo profile, credentials or client, and makes no native API or Git requests.
`publication_enabled` remains an independent control. Installing this code does
not activate native discovery, admission, publication, mirroring or a primary
change.

Set these **top-level** service configuration keys before `[settings]`:

```toml
forgejo_mode = "disabled" # disabled | observe | admit
forgejo_profile = ""      # absolute private JSON path, used only when enabled
forgejo_admission_enabled = true # initial runtime setting; effective only in admit mode
```

The equivalent environment variables are `TAUCETI_QUEUE_FORGEJO_MODE` and
`TAUCETI_QUEUE_FORGEJO_PROFILE`. Source enrollment is startup configuration, not
a mutable worker request or PR-controlled setting. Enabled modes require the
existing `admission_source = "policy"`. Keep using the existing queue database,
clone, GitHub App credentials, claims, retained refs and publication outbox.
Run a single writable service for that database; all service modes acquire the
same private process lock.

`observe` runs a separate direct native admission poller and records its decisions
in the existing admission ledger. It does not approve native inputs or mutate
Forgejo. GitHub admissions, worker claims, builds and landings continue through
the existing queue. Native discovery errors appear in status without stopping
GitHub discovery. The poller lists every open Forgejo PR at most once per
`approval_poll_interval_seconds` (or at once when discovery is requested, for
example by re-enabling Forgejo admission), and spends the passes in between,
each bounded by `reconcile_interval_seconds`, on evaluations. Each of those
passes first lists, newest first, only the open PRs Forgejo updated since the
newest update time already seen (less two minutes, and less the length of the
last full listing), so a new PR, push, label or comment is seen within a pass;
a recent listing that needs more than four pages of 50 asks for a full listing
instead. Editing a comment does not change a Forgejo PR's update time (the review bot
edits its scoreboard in place), so each of those passes also reads the
repository's comment feed for comments created or edited since its last read
(the position is kept across restarts, and moves only after a complete read)
and evaluates again any settled PR with a new scoreboard or recovery request or
an edited comment. Evidence neither shows is rechecked
`forgejo_recheck_seconds` (default 6 hours) after a PR's last evaluation. The
runtime setting `forgejo_recent_listing` (default true) turns the recent
listings and the comment feed off.
In `admit` mode the comment feed also carries `self-tested` requests, read as
TauCeti's GitHub `labels-from-comments` workflow reads them: a standalone,
unindented `self-tested` or `-self-tested` line, the last one winning, in a
comment created since the feed's last position and never edited (the feed shows
only the current body, so an edited comment is not a request; repost instead),
and never in a review scoreboard. Each such comment becomes one
`self_tested_request` outbox entry, keyed by the comment, which applies or
removes the label as the queue's publisher only if the commenter is the PR's
current author, and adds it only while the PR is open. The queue records each
commenter's newest request per PR, so an older entry performed later (a retry,
or a comment the feed found late) reports `superseded` and changes nothing. This is how a contributor fleet, whose account cannot edit
Forgejo labels, declares local verification.
With `forgejo_commands_enabled` on (default off, decision 263), the comment feed also carries
queue commands: a comment created since the feed's last position, never edited, not a
scoreboard and not from the queue's own account (`publisher_id`), with a `gerat ...` or
`bors ...` line as `commands.parse` reads it on GitHub. Each becomes one `queue_command`
outbox entry keyed by the comment, so a comment read again or edited later never runs twice.
The entry reads the live PR and the commenter's permission before any effect, so a failed read
retries cleanly; once effects start it is marked started and never runs again, even if its reply
fails. An entry older than a command on the same PR that has already run reports `superseded`
and does nothing, so a retry can never undo a newer command.
Performing it runs the comment through `commands.run_comment` exactly as a GitHub comment is
run, with the same replies. The permission is the commenter's Forgejo repository permission,
read by the account ID the comment carries (`ForgejoSourceAdapter.repository_permission`), never
by a GitHub login of the same name: `write`, `admin` or `owner` may approve, unapprove and set
priority, and `admin` or `owner` counts as a repository admin (emergency requests, and the
merge base recorded with an admin approval). An approval made this way is a person's approval
(`issue_comment` evidence) like one made on GitHub. It still cannot carry a Forgejo PR outside
the native path policy into a batch: such a PR waits, as before, with
`require GitHub primary and a GitHub-only batch`; open those changes on GitHub.
Because mixed
landing freezes a contribution at admission, an approved Forgejo input is read
once more just before it joins a batch: unless the PR still shows the listed
facts admission evaluated (head, state, labels, body, update time, comment
count) and the merge base it was reviewed against, and unless its review, read
and judged once more, still admits the same scoreboard, the insertion is held
and the PR is evaluated again, and a blocking
label (`hold`, `wip` and the others approval refuses) holds it while it stays.
`admit` enables native inputs in that same queue, including
qualified repair tasks and exact candidate CI. Pause new native acceptance with
the authenticated runtime setting, keeping `forgejo_mode = "admit"`:

```sh
tauceti-queue settings set forgejo_admission_enabled false
# Resume with a fresh evaluation of currently open native heads:
tauceti-queue settings set forgejo_admission_enabled true
```

The setting persists across restart. Accepted waiting/reserved inputs, existing
batches, paid repair claims, CI, source publication and main synchronization
continue while new native acceptance is paused. GitHub intake continues. A
concurrent native poll cannot admit new work after the pause takes effect; a
resume invalidates observations for unaccepted work and reevaluates it.
`publication_enabled = false`
continues to prevent queue publication and CI dispatch.

An explicit private profile uses this shape. IDs, paths and revisions below are
examples, not deployment values. Profile and credential files must be owned,
private regular files as required by the existing control-policy loader.

```json
{
  "schema": "tauceti-queue.mixed-sources/v1",
  "github": {"forge": {"kind": "github", "url": "https://github.com"}, "name": "team/Math", "id": 101},
  "forgejo": {"forge": {"kind": "forgejo", "url": "https://git.example.org"}, "name": "team/Math", "id": 41},
  "publisher_id": 4,
  "source_token_file": "/home/operator/.config/tauceti-queue/native-source-token",
  "execution": {
    "configuration_file": "/home/operator/.config/tauceti-queue/ci-source.toml",
    "policy_file": "/home/operator/.config/tauceti-queue/ci-source.json",
    "credentials_dir": "/home/operator/.config/tauceti-queue/execution"
  },
  "mirror": {
    "forgejo_token_file": "/home/operator/.config/tauceti-queue/native-main-token",
    "forgejo_writer_id": 6,
    "github_credentials_dir": "/home/operator/.config/tauceti-queue/github-mirror"
  }
}
```

Observation needs only the schema, source identities, publisher ID and
source token path. Older profiles' `reviewer_ids` and `authority_generation`
keys are accepted and ignored. Admission additionally requires execution and mirror roles.
`check-config` validates the profile shape; it does not prove enabled-mode
readiness. Startup also validates policy/configuration bytes, stored source
bindings, credentials and remote repository identities.
Execution-main selection happens when preparing a new CI request, so an
execution outage or invalid new caller does not prevent the service from
starting and serving existing work. Request preparation reports and retries
the execution error through the existing CI freeze-error path.
Validate an enabled configuration against a disposable queue before applying it
to the live service. A configuration check alone is insufficient for rollout.
The source account needs repository access sufficient to read the
repository permissions of commit-status creators. It also lists the Forgejo
`reviewers` team for review admission, so its token needs `read:organization`.
It finds the team in the organization's team list, which Forgejo gives every
member of the organization, and Forgejo lists a team's members only to the
organization's owners and the team's own members (and site administrators),
not to other members of the organization. No site-administrator rights are
needed: the supported role is an owner of the organization outside `reviewers`,
and a plain member of `reviewers` also works. The queue drops its own account
from every listing, so it never signs whatever its role; as a member of
`reviewers` it must also be kept by the reviewers sync (`forgejo_team_sync
--keep <login>`, set through `TAUCETI_QUEUE_REVIEWERS_SYNC_ARGS` in
`~/.config/tauceti-queue/environment`). With neither role the listing is
refused. A listing that fails for any reason leaves Forgejo PRs pending; the
cause, naming the role a refusal lacks, is logged once and shown under
`signers` in the Forgejo observation of `/status` (`listed`, `listed_at`,
`error`). In admission mode its authenticated native ID must match
`publisher_id` before source publication or retention. Protect the native CI
retention namespace for that actor. The protected-main writer must use a
separate actor and token. The GitHub execution App role is repository-ID-scoped
with `contents:write, actions:write`; the follower mirror uses its separate
`contents:write, workflows:write` role. No role is inferred from `gh` login or a
similarly named account on the other host.

Native review admission is the same as GitHub's. The shared review policy
counts the newest completed scoreboard for the current head and merge base
that a member of the Forgejo `reviewers` team posted (`forgejo_admission_signers`,
kept equal to `@TauCetiProject/reviewers` by `forgejo_team_sync --github-team`);
the hard boundary is CI, scope, the axiom audit and bump-guard. Reviewers publish with the common Review poster, as on GitHub, and
older boards carrying a `tauceti-source:v2` provenance block still count. Only
recovery holds are author-bound: a `Merge-queue recovery for head` comment
counts from `publisher_id`, as GitHub counts it from the queue's bot logins.

Forgejo, like GitHub, accepts `POST /repos/{owner}/{repo}/statuses/{sha}` only
from users with write access to the repository's code. Forgejo Actions also
posts statuses, as its system user, for any workflow a PR brings, under a
context the workflow names. A native `build`, `scope`, `bump-guard` or
`self-tested/*` status therefore counts only if its creator currently has
write, admin or owner permission. Mixed admission ignores native statuses
altogether and requires exact candidate CI.

Credential-path, caller and mirror changes preserve paid repair claims, which
bind to the enrolled repositories, queue epoch and CI scope. Landing always
rechecks the current review verdict.

The execution policy must enroll both exact repository identities in its
`member_sources` array. Its `source` is the Forgejo **retention** repository;
`execution` is the independently configured GitHub Actions repository. They need
not match the original source of any member. Deploy the pinned shared harness,
`.tauceti/ci-source.json` and matching `.tauceti/ci-source.toml` to the trusted
execution caller before enabling admission. Ordinary GitHub CI keeps using the
project's `tauceti.toml`. The private policy and configuration enroll the source,
execution and harness repositories and credential origin. New requests read the
current policy and configuration from protected execution `main`; normal tooling
and configuration updates there do not require replacing the private bootstrap
files. Changing enrolled repository identities or credential roles remains an
explicit configuration change. Legacy GitHub attempts already running retain
their original CI path. See the shared Tools source-candidate contract for the complete
workflow and token setup.

A mixed batch freezes every original source, native repository ID, PR number and
accepted head. Same-numbered PRs have distinct membership, refs, provenance,
claims and publication destinations. Native provenance includes the repository
ID, for example `forgejo:https://git.example.org/team/Math@41#7`. Repair refs and
repair-worker authentication continue using the GitHub queue repository. The
mixed task schema preserves member identities through worker checkpoints and
refuses missing or stale authority bindings. No native source credential is sent
to the repair worker. New runners advertise the mixed task schema when claiming;
older runners receive legacy work only and cannot park a mixed claim until expiry.
Deploy the matching repair runner before enabling mixed admission. CI validates exact retained bytes, full mixed lint and the
existing per-member scope/dependency gates; landing rechecks original heads,
targets, holds and current review authority.

A GitHub PR whose own diff leaves the native path policy (paths under the
policy's prefix plus its allow list: `.github/`, `scripts/`, docs, `README.md`,
`AGENTS.md` and so on) is a control-file change. It needs a repository admin's
approval of its head, as GitHub's `scope` check has always required. Under GitHub
primary such an approval only authorizes the scope: the PR then joins ordinary
batches, Forgejo members included, like any other approved PR (decision 344,
"Admin scope grants in ordinary batches" below). Without one, a batch with a
Forgejo member refuses it and it goes into a GitHub-only batch in its turn, whose
GitHub CI checks the approval. Under Forgejo primary every batch goes through
source-candidate CI and lands on Forgejo first, and these changes wait with an
explicit reason (`require GitHub primary and a GitHub-only batch`); switch
temporarily to GitHub primary to land them. A primary change to Forgejo refuses
pending batches containing these changes.

### Admin scope grants in ordinary batches

Under GitHub primary with mixed sources admitted, each waiting GitHub input is
classified once before routing (`_classify_control_inputs`): its own paths
outside the native path policy, from its merge base with `main` to its accepted
head, are stored in `evidence.control_paths` with that merge base
(`evidence.control_merge_base`) and `evidence.control_files`, and a control-file
input gets `no_repair`, which no label event clears. A push makes a new input,
which is classified again. An input is not probed until it is classified (status
reason `control-lane: waits for its head to be classified`).

The input holds a **grant** (`_scope_grant`) when the admin approval the Bors
feed publishes for it (`feeds._admin_scope`: the original `gerat r+`/`bors r+`
evidence or `evidence.admin_reapproval`) names exactly its accepted head and that
merge base. `lakefile.toml` and `lakefile.lean` are never granted: their own
attestation accepts only a narrow class of changes, so such a PR keeps the
GitHub-only route (or `bors emergency`). A grant never carries over to another
head, and a Forgejo PR never holds one.

A chain may change a path outside the policy only through a grant
(`scope_grants.violations`), checked before insertion, on every repair
submission and again at promotion:

- each first-parent commit that changes such a path is a single-parent queue
  commit whose `Source-PR` and `Accepted-Head` trailers name a member holding a
  grant, and the member's own diff changes each of those paths;
- each of those paths has in the commit exactly the tree entry it has at the
  member's accepted head, so neither a replay nor a repair changes what the admin
  approved. A repair may never edit the member itself (`no_repair`), nor add such
  a path to another member's commit.

Source-candidate CI applies the same rule from the immutable candidate
(TauCetiTools `ci_candidate_workflow.member_scope_approval`, in `member-policy`):
it reads the approvals from the queue's feed (the record GitHub's batch `scope`
check reads), requires the approver to be a repository admin now, and only then
treats the candidate's restricted paths as approved. A feed or permission it
cannot read makes `scope` an infrastructure result to retry, not a failure to
repair. Promotion rechecks each grant on the member's input and asks GitHub,
through the admin cache, whether the approver is still an admin; a refusal holds
the promotion (`reconciliation-required`), and an unreadable answer defers it.

To land such a PR sooner, use the separate commands, never the approval:
`gerat r+ p=10` (or `gerat p=10` once approved) puts it ahead of lower
priorities in the insertion window, so it normally joins the next ordinary batch
without overtaking any batch, and `gerat emergency` lands it next in a batch of
its own ([operations.md](operations.md), "Landing a PR
urgently").

### The control-file lane

Decision 344 replaced the lane with the grants above: an admin's approval of a
control-file PR should authorize its scope, not jump the queue. The lane remains
as the rollback, behind `control_lane_enabled` (off by default, and off in
production since 6 Dec 2026). With it on, every rule in this section applies and
control-file inputs never enter ordinary batches, granted or not.

Before grants, a control-file PR blocked Forgejo PRs in both directions: probed
into a batch with Forgejo members it was refused, and once it was in a GitHub-only
batch every Forgejo PR probed there was refused (`native candidate needs a
compatible batch or changes within the native path policy`) until that batch
landed. The `control_lane_enabled` setting gives these PRs a lane of their own.
It applies only while mixed sources are admitted under GitHub primary; otherwise
every rule below is off.

- **Eligibility.** Every control-file input (classified as above) goes to the
  lane, whether or not it holds a grant. This covers `.github/`, `scripts/`,
  lakefiles, docs and any other path outside the policy. A PR that also touches
  native paths goes to the lane whole. Forgejo PRs are never lane members: one
  outside the policy keeps today's wait.
- **The lane batch.** At most one open lane batch (`batches.lane = 'control'`)
  exists. It is created on `main` when a control-file input waits, takes every
  waiting control-file input first in first out, and is removed when it is empty
  and stale or nothing waits for it. Ordinary insertion never probes a
  control-file input, so ordinary batches never carry paths outside the policy.
  The lane batch does not count against `open_batch_limit` and gets no
  preparation, pre-rebase or successor sealing.
- **Priority.** When the head lands, the next head is the emergency batch if any,
  then the lane batch, then the oldest ordinary open batch. The lane never evicts
  a running head (status reason: `control-file lane batch N waits for head M to
  land`) and has no fairness guard: lane heads may run back to back. Claimed
  `pre_rebase` and pre-rebased `prepare` work on the ordinary successor survives
  a lane head as it does an emergency head, and a pre-rebase made on the previous
  head's tip is carried onto `main` by replay when the successor seals.
- **Yielding to a prepared batch (decision 330 B).** A lane head that goes ahead
  of the next ordinary batch makes that batch's preparation useless: it was
  verified on the tip `main` is at now, so after the lane lands it is carried
  onto the lane by replay and verified again, about one prepare's time (1504 lost
  62 minutes for one PR on 4 Dec; on 6 Dec lane batch 1554, one doc PR, took the
  slot from 1549, whose 100-PR preparation had run 65 minutes, and lane batch
  1555 followed it). So with `control_lane_yields_to_prepared` on (the default),
  the lane batch lets the oldest ordinary open batch go first when that batch's
  preparation on `main` is finished (`pre_rebase_prepared` is its pre-rebased
  tip, or it was prepared on its own base and that is still `main`) or claimed by
  a worker; while a claimed one runs, the slot stays empty
  for it, as it would without a lane batch (status reason: `control-file lane
  batch N goes after open batch M, whose preparation on main it would
  discard`). A preparation counts once it is claimed, with no minimum progress:
  it starts before the previous head is sent, so by the time that head lands it
  has normally run for that head's whole CI round, most of a prepare. An
  unclaimed task, or a preparation on an older tip, has nothing left to lose, and
  the lane goes first. The lane yields at most once (`state:control_lane_yielded`,
  cleared when it becomes the head): it is the next head after the batch it let
  through (after any emergency batch), whatever has been prepared since, and
  until then the batch after that one is not prepared on the running head's tip,
  which the lane would discard in turn (`control-file lane batch N goes after
  head M` in its pre-rebase status); it is prepared on the
  lane head's tip instead ([controller.md](controller.md), "Unchecked control-file
  lane tips"). So a lane PR waits at most one more cycle. The journal records
  `control-lane-yielded` (`to`: the batch it let through) in the same transaction
  as that batch's seal, and the counter `control_lane_yields`.

  **Urgent control-file fixes.** To land one PR now (a fix for a broken `main` or
  for staging), use `bors emergency` ([operations.md](operations.md), "Landing a
  PR urgently"): the emergency batch goes ahead of both, and with
  `emergency_evict` on it takes the head from a running head. To restore the old
  order for the whole lane, run
  `uv run tauceti-queue settings set control_lane_yields_to_prepared false`.
- **CI.** A lane head has only GitHub members, so it is dispatched through
  GitHub-native `pr-build.yml`, whose `scope` status checks the admin approval
  for every restricted path. A lane head that changes `lakefile.*` or Lean files
  under `scripts/` changes Lake build inputs: it gets no cache hit and the next
  head waits for its base cache to be published.
- **No repair.** A control-file input has `no_repair`, as in ordinary batches.
  Repair agents never edit it: a failing lane head goes to repair like
  any other, and a repair may only empty a member, which the queue then
  withdraws as `problem-anticipated`. The
  withdrawal comment says the queue does not edit control files.

Status shows `lane` on every open batch and on the head, `control` on each
waiting input, and the number of waiting control-file inputs in
`waiting.control`. The journal records `control-classified`,
`control-lane-opened` and `control-lane-head`.

**Enabling.** Deploy with the setting off, then run
`uv run tauceti-queue settings set control_lane_enabled true` (or post
`{"control_lane_enabled": true}` to `/admin/settings`). The next tick classifies
the waiting GitHub inputs and opens the lane batch.

**Disabling.** Set it to `false`. A live lane batch is then staged as an ordinary
open batch, oldest first, and nothing else needs cleaning up. Inputs already
classified keep `no_repair`; those classified before decision 344 are classified
again to record their paths, and then follow the grant rules.

**A batch that already carries a control-file PR.** Enabling the lane does not
move members inserted before it: membership of a batch is fixed, and the queue
has no command that removes a member from an open batch. Such a batch keeps
refusing Forgejo PRs until it seals, and it drains naturally when it lands. The
Forgejo PRs it refused are not lost: their conflict marker names only that
batch's base, so they enter the next ordinary open batch as soon as one exists.
To confirm that a batch is in this state, list its paths outside the policy in
the queue clone on the host: `git diff --name-only <base> <tip>`, filtered by the
policy prefix and its allow list. A `grep -v '^TauCeti/'` alone also flags
allowed files such as `TauCeti.lean`, `lake-manifest.json`, `lean-toolchain` and
`docbuild/docs/references.bib`.

Each new mixed/source-candidate request captures the configured execution
repository's protected `main` SHA, `.tauceti/ci-source.json`, matching
`.tauceti/ci-source.toml` and the configured caller at that exact commit. The
caller runs the shared harness from TauCetiTools `main`. Source, execution, harness,
credential origin and enrolled member roles must match enrollment; a candidate
branch cannot select a caller or grant credentials. The execution repository
can be separate from the GitHub content repository.

The queue does not read the caller's harness literals and asks no broker before
dispatch. The restricted runner groups admit exactly
`TauCetiProject/TauCetiTools/.github/workflows/<file>@refs/heads/main`, and the
queue accepts a result only from a run whose referenced `pr-build.yml` is that
harness at `refs/heads/main` (TauCetiTools `ci_candidate`).

Ordinary reviewed changes to `.github`, `.tauceti`, `scripts` and `tauceti.toml`
on protected execution `main` are available to the next request without a
private caller approval or service restart. Existing frozen requests retain their
original caller, policy and configuration across retries and process restarts.
The run's caller, harness, configuration, candidate and attestation must match
that original request. A caller that moves before dispatch is a proven non-send;
the existing retry path prepares a fresh request. A lost dispatch reply is
resent with a fresh request once a complete run listing still shows no run for it
after `dispatch_timeout_seconds`.

Forgejo-to-GitHub follower publication checks controls against the captured
GitHub content `main` base, with the existing ancestry and expected-old checks.
It has no separate manually approved caller pin. Scope checks still prevent a
native candidate from changing trusted execution controls.

GitHub starts as primary. Landings enqueue follower synchronization in the
existing retryable outbox. Both primary writers use an atomic expected-old Git
lease and verify ancestry locally. A lost landing reply is reconciled by reading main;
a lost mirror reply is reconciled by reading both tips. Sync refuses divergence
and only fast-forwards. Queue status reports primary, generation, native
observation errors and the last confirmed sync. The old Bors-compatible feed
contains only GitHub members; it must never attribute a native PR to a GitHub
number. The main queue status and mixed repair schema expose qualified members.

The authenticated GitHub-admin operation below changes primary and the queue's
sync direction together. Use the existing service HTTP authentication mechanism:

```text
POST /admin/primary
{"primary":"forgejo"}
```

Use `{"primary":"github"}` to reverse it. This operation serializes with queue
landing, reconciles due outbox work, refuses uncertain pending landings and
requires identical protected `main` tips. It increments a durable generation so
old promotion intents cannot write in the new direction. Open PRs, queue entries,
claims and running CI remain in place. Reuse still requires the original frozen
candidate and applicable authority. Native primary requires a working GitHub
follower preflight. Disable the earlier standalone GitHub-to-Forgejo timer when
the queue takes ownership of synchronization. Do not run independent merge
queues or permit direct main writes on either host.

Use `forgejo_admission_enabled = false` to pause intake. Completely disabling
source access with `forgejo_mode = "disabled"` is for an unused or decommissioned
integration, not an operational intake pause. Without native access, retained
native batches wait for source recovery; a native-primary ledger requires its
active mixed configuration. Production enablement, hosted mixed CI/landing
evidence and production primary changes remain separate rollout actions.

### Landing GitHub work while Forgejo is unavailable

Under GitHub primary, a batch with no Forgejo member and no earlier
source-candidate attempt dispatches and lands through GitHub alone; a batch with
a Forgejo member needs Forgejo for both. When Forgejo cannot be used, hold
Forgejo inputs out of insertion, then break apart the batches that hold them:

```sh
tauceti-queue settings set forgejo_placement_enabled false
# POST /admin/evict-native (repository admin), body {} or {"withdraw": [<GitHub PR>, ...]}
```

`/admin/evict-native` removes every live batch (head and open) with an active
Forgejo member or a named GitHub PR; all their members wait again at their
original age with their approvals, and their repair edits are discarded. GitHub
inputs are inserted into new GitHub-only batches; batches already GitHub-only
are kept. A named PR is cancelled as `bors r-` would. It is refused while
`forgejo_placement_enabled` is true. Once Forgejo works again, set it to `true`
and the waiting Forgejo inputs are inserted as usual.
