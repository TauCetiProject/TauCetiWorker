# Persistent workers

Worker data (`state/`, `checkouts/`, `logs/` and `host-repositories/`) lives in
one data root. An installed package (`uv tool install`, pip) uses
`$XDG_DATA_HOME/tauceti`, else `~/Library/Application Support/tauceti/data` on
macOS, else `~/.local/share/tauceti`, so upgrading or reinstalling the code keeps
it. A Fleet runtime uses `<fleet data>/worker-data/root` (normally
`~/.local/share/tauceti-fleet/worker-data/root`), shared by every runtime
revision; it keeps `~/.local/share/tauceti` only while that holds worker state
and the fixed root does not. A source checkout keeps it beside the code,
gitignored. For the legacy TauCeti project, `TAUCETI_LEGACY_DATA_ROOT` selects
another absolute directory; round, verification and cleanup subprocesses inherit
it, and bundled scripts and prompts remain with the code. Changing the location
does not move data: the cleanup collector deletes data an earlier installation
left in its package directory, and on Fleet hosts other runtimes' roots, once no
worker or round holds their locks.

A data root inside a virtualenv looks disposable, so `tauceti doctor` fails and
a worker loop refuses to start when it would create data there. Data already
inside one only draws a warning; move it out by renaming each part into the new
root and leaving a symbolic link at the old name. While workers run, swap the
part with a link created beside it in one step (`mv --exchange`, coreutils 9.5),
then rename the swapped-out directory into the new root: a separate rename and
`ln -s` leave a moment where a worker can recreate an empty part at the old name. The collector treats a root
whose parts are symbolic links into another as an alias: it collects the target
once, through the selected root, and never stages or deletes it through the link.

## Fleet admission and reporting

TauCetiFleet can supervise a separate worker configuration without adopting this
account's existing manager. Its `TAUCETI_FLEET_ADMISSION_FILE` names a private,
controller-owned version-1 JSON policy with `expires_at` and an allowed `workers`
list. The controller refreshes it while running. Missing, malformed, expired, or
clock-inconsistent policies prevent new rounds and paid Claude API admissions;
an already-started agent session runs to completion. A review round is checked
before its engine starts; its engine builds nothing and its reviewers have no
shell, so its paid Claude API calls are admitted without a further fleet check
(funding checks still apply to each call). Workers report
`waiting-capacity` while draining instead of being terminated. Workers without
the environment variable behave as before.

Each round also records, in the worker's runtime status, the authoring
backpressure it enforces: `authoring` holds the account's open non-draft PRs on
every forge it counts (`sources`, per forge, and their sum `count`), the forges
it counted (`forges`) and whether every one of those counts was known
(`complete`), the `limit`, whether roadmap authoring is `blocked`, the roadmap
`scope` the count covers and its `skip` list, and `observed_at`. A forge the
round surveys counts from that survey; a project forge it does not survey is
read cheaply (see [roadmap backpressure](reference.md#roadmap-backpressure)), so
workers with different forge selections report the same account total. A
starting loop clears the previous report.

`TAUCETI_FLEET_MACHINE_ID` and `TAUCETI_FLEET_EVENTS` opt into a private JSONL
provenance journal. Successful PR creation and GitHub mutations record machine,
worker, repository and PR identity. Branch pushes record assistance when the PR
identity is known. These observations are statistics only: they never authorize
CI, reviews, merges, cache publication, or another GitHub mutation. No request
body, command line, credential or agent prompt is retained. Event reporting is
best effort and cannot fail a successful publication.

Fleet's admission policy may also contain advisory `roadmap_focus`: `areas`
(directory names), `workers` (designated slots), and optional `fractional_worker`
and `fractional_percent` for a fractional slot. Designated workers select an
area before their survey from the intersection of that list and their eligible
live areas, then run the normal maintenance, review, and authoring cascade within
that area. The fractional slot takes that draw with the supplied integer
percentage each round. A focus area is drawn whether or not it is core. Other workers retain
the ordinary random draw among the core roadmaps, and a worker with a
[target list](target-lists.md) draws from its list instead. Explicit `--roadmap-only` and
`--roadmap-skip` settings retain precedence; the usual maintenance and review
priorities apply within the chosen area. Stale/malformed focus or no remaining
eligible focus areas falls back to ordinary selection. Fleet controls this live through
`tauceti-fleet focus HOST --percent 20 --areas PDE,SymplecticGeometry`; changing
it does not restart workers or change admissions. The share describes focused
slots, not runtime or output quotas. Focused slots retain the shared account-wide
open-PR limit. If that limit prevents authoring and the selected area has no
available maintenance, the slot falls back to the ordinary global cascade.

Fleet installers can query `_fleet-protocol` to verify this integration before
starting workers. The response is local, contains no credentials, and launches
no agents. `"graceful_restart": 1` there (and in the manager's `ping` reply)
means a manager `restart` request waits for the worker's current round; see
[Restarts and rolling deploys](#restarts-and-rolling-deploys).

On Linux, Fleet sets `TAUCETI_WORKER_SLICE` to keep each worker's entire process
tree in an independent systemd scope, sharing the existing pool's memory and CPU
limits. A manager-service restart preserves these workers and adopts them again.
Explicit Fleet updates stop the worker slice, including surviving scopes; a
manager-service stop alone is not a whole-fleet stop. `manager-stop` still stops
workers unless `--leave-workers` is selected. Scope setup errors are reported as
degraded isolation and work continues in the same wrapper process. Journal and
status storage are never required for recovery. Standalone and macOS managers
retain their existing launch and shutdown behavior.

Persistent workers are declarative. You describe the workers you want in
`workers.toml`, and a manager process reconciles reality against that file:
starting missing workers, stopping removed ones, restarting changed ones, and
backing off repeated failures. They do not belong to a terminal session.

## Source selection

Worker definitions select the same sources as `tauceti work`. Existing definitions
keep their GitHub-only defaults. For a Forgejo worker, set:

```toml
github = false
forgejo = true
new_pr_forge = "forgejo"
```

Set both source booleans to `true` to maintain PRs from both sources. New PRs use
`new_pr_forge`, independently of maintenance selection. Configure all three fields
for native authoring; without an explicit destination, new PRs still default to GitHub.
These fields are available in `workers.toml`. Credentials use the existing
private Forgejo token-file configuration. Source changes wait for the worker's
current round to finish; other workers retain their running processes and settings.

A both-source worker offers existing PR work by closeness to landing across both
forges. Every review of a Forgejo PR, whoever authored it, counts as close to
landing as a re-review, including a first review and a retry at a head whose
review errored. All of them are drawn in one age-weighted random order, ahead of
fixes, so neither kind starves the other. (Forgejo always has a fix left, so a
Forgejo review offered after the fixes would never run.) Set `prefer_forge = "github"` (or `"forgejo"`, or `--prefer-forge` for
`tauceti work`) to offer that forge's rebases, re-reviews, fixes and first reviews
before any of the other forge's. Automatic bumps still come first and overlap work
last on either forge, and the worker falls back to the other forge when its
preferred forge has nothing claimable. Giving part of a pool a preference keeps
one forge's backlog from starving behind the other's higher-tier work.

Set `review_first = true` (or `--review-first` for `tauceti work`) to have a worker
offer re-reviews, then first reviews, on either forge before any other PR work. Automatic
bumps still come first and overlap work last, a forge preference still orders the forges
inside each step, and the worker falls back to the normal landing order (rebases and the
rest) when no review is claimable. A few review-first workers keep approvals flowing into
the queue while the rest of the pool works through long conflict rebases.

Set `TAUCETI_PRIORITY_LABELS` in a worker's environment to a comma-separated list of labels
(case-insensitive, for example `grh`) to have every reviewer's worker review PRs carrying one of them before
any other PR work, on either forge. On a fleet host, `tauceti-fleet workers HOST --env
TAUCETI_PRIORITY_LABELS=grh` sets it for every worker and `--unset-env TAUCETI_PRIORITY_LABELS`
switches it off; empty means off. Label names may contain spaces. Those reviews share the
automatic bumps' lead (a bump's rebase or repair on either forge still comes first), skip the
previous reviewer's first-refusal window and the review throttles, and on Forgejo their review
state is refreshed first. A roadmap focus slot first looks across every area for that leading
work (bump work and priority reviews) and returns to its focus area when none is claimable.
Everything else that
guards a review still applies: the build must be green, one worker claims each head, an
unchanged head is not reviewed again, a review that errors backs off, and contest replies are
still answered. Only reviews move: fixes, CI repairs and rebases of a priority PR keep their
usual place, so the fleet does not race other agents pushing to it. Labels are read with each
round's survey (GitHub's shared state takes label changes from webhooks), so a newly labelled
PR is picked up by the next worker to start a round.

Each host remembers which heads of a PR review sent back for a fix. Once review has
sent back 6 earlier heads of a PR on a host and asks for changes again, the next worker
there that confirms the fix on the live PR closes the PR instead of fixing it, if the
fleet maintains it: the account's own PRs and adopted Forgejo authors' PRs. The closing
comment says the branch is kept and that the `keep` label keeps the PR open. Any other
PR the fleet fixes, such as a contributor's, stays open, and the host stops offering it
fix rounds. The count is per host, so a PR fixed on several hosts can take more rounds
before it closes. An approval resets it: the first time a worker on the host sees review
pass a PR's current head with every rubric green, the host forgets the heads sent back
before it.

A review that errors without completing a review (the engine cannot produce one) is
retried with a back-off: an hour after the first error, doubling after each further one.
After 6 errors on a host, the next worker there closes the PR if the fleet maintains it,
with a comment that quotes the allow-listed failure categories, keeps the branch and
offers the `keep` label. Any other PR just gets no more review rounds from that host. A
completed review resets the count. No tracking issue is filed.

While GitHub is rejecting the account's comments and the host's publication pacer is
backing off, a both-source worker offers GitHub reviews after all its other work,
including review-first workers. A review started then would finish its model work and
then wait, holding its slot, until GitHub accepted its comments again. Automatic bump
reviews keep their lead, and the review is still offered when nothing else is claimable.
Priority-labelled reviews wait too, and come first among the waiting reviews.

## Locally verified publications

With `self_tested = true` and `TAUCETI_VERIFY_HELPER=1`, the worker applies
`self-tested` after an authoring or repair round publishes ordinary mathematics
entirely under `TauCeti/`. Every verification phase must succeed in that round,
and the receipt's source inventory must exactly match the published commit.
Pin changes, infrastructure changes and full-lint/lint-repair requests do not
qualify. This is the same eligibility check for GitHub and Forgejo.

Both forges use the same add-label flow through their source adapters; no picker
or separate status publication is required. On Forgejo a contributor fleet's
account (the `contributor-fleets` team) has no write on the pull-requests unit,
so Forgejo refuses its label edit with HTTP 403. The worker then asks instead,
as on GitHub: if its account is the PR's author it posts a standalone
`self-tested` comment, and the queue's publisher applies the label (see
docs/queue/mixed-sources.md). After one refusal the worker goes straight to the
comment, and it does not post again while its own request is under an hour old.
Agents get the same instruction. This route does not change any
team's permissions.

The label is a persistent author declaration. Keep it through fix/rebase pushes
after successful verification; remove it when verification fails or is
incomplete. Authors can apply it themselves after verification, and the worker
also applies it when it finds the complete matching receipt after a round.
An unavailable or invalid receipt never produces an automatic label. Ordinary
PR-CI eligibility is checked independently at admission.

Forgejo does not currently run an individual Actions build for each PR. Reviews
still run, and every mixed merge-queue candidate requires its full CI build and
audits before landing, including self-tested members. Source statuses cannot
replace that candidate CI. For live deployments, preserve every per-worker
`env` entry, including any `TAUCETI_ROUND_WORKTREES=0` opt-out; the verification
helper can also be enabled in the worker manager's service environment.

## Dependency bumps

Bot-authored `bump-mathlib/` PRs hosted on TauCeti are repaired until they land.
Their build, rebase, review-error, review-fix and contest attempts are not permanently
capped. A head whose build is still pending, or whose `build` status says the build was
cut off or failed on infrastructure rather than on the source (TauCetiTools'
`self_tested.red_build`, for example a build cancelled at the six-hour job timeout), gets
one round from each worker (the round counters are per worker); only a red build earns
repeated rounds on the same head. Existing loop backoff, quota pacing, branch claims,
and explicit holds still apply. Workers checkpoint coherent partial source repairs
before their round deadline; full CI, audits, and current-head reviews authorize merging.

Bump work comes before all other work in every round. Each enabled stage's
candidates on a bump PR (conflicts, a red build, review findings and pending
reviews) are offered first, in stage order, ahead of progress reports and
every other PR, and a bump review does not wait for its previous reviewer's
first-refusal window. Main lands large batches every half hour or so, so a bump
that waits its turn goes stale before it can be admitted. No worker is reserved
for bumps: one branch claim serializes edits anyway, and every worker whose
`only` list includes the stage picks the bump first.

After a host round pushes a new bump head, the worker runs the full local
verifier (`tauceti verify`, bump policy) on that exact commit with the same
build-cache view the agent used. If it succeeds and GitHub still reports that
commit as the PR head, the worker applies `self-tested`. Review and queue admission
validate eligibility directly (bump-only paths and the real `bump-guard`
validation), without waiting for an Actions receipt or
the ordinary PR build. The agent's
own claims are never consulted. Bubble rounds, a dirty checkout, a moved head,
or a failed or incomplete verification (capped at 45 minutes) leave the PR on
ordinary CI, which the push has already started. The label persists through pushes and fix rounds; withdraw it if local
verification fails or is incomplete. Set
`TAUCETI_BUMP_SELF_TESTED=0` in a worker's `env` to turn this off.

## Rebase retry budget

For genuine Git conflicts, a tended PR gets three rebase attempts between verified progress checkpoints.
The ordinary survey records a checkpoint when the current head has a successful
`build` status, GitHub reports it mergeable, and it has no `needs-rebase` label.
A distinct green head can renew the allowance once; rebuilding or repeatedly
observing the same head cannot.
Unverified pushes, comments, agent exit codes, failed or pending CI, unknown
mergeability, drafts and hold labels do not renew it.

Trusted merge-sweep handoffs retain the existing three-attempt per-PR cap. A
handoff can start from a branch that is already green and mergeable, so another
green push does not establish that the reconciliation succeeded. A missing or
failed handoff-comment read never bypasses the `needs-rebase` label's hold on
budget renewal.

The evidence comes from the existing survey, without extra GitHub reads or agent
sessions. Each worker keeps its checkpoints with its existing counters. A round
charges and refunds the allowance it selected even if another survey observes
new progress while that round is running. Old integer counter files remain
intact; PRs with no verified checkpoint keep their existing allowance. This is
a per-worker bound, as before, not a fleet-wide attempt limit.
Unreadable or malformed checkpoint/counter evidence suppresses rebase work with
a diagnostic reason. Counter and checkpoint writes use atomic, synced replacement.

## Quickstart

Nothing needs to exist first. `workers add` creates the config, writes the
definition, and starts a manager:

```bash
tauceti workers add                        # an enabled worker1, the whole cascade
tauceti workers add reviewer --only review # a focused, named worker
tauceti workers                            # desired and actual state
tauceti workers logs --follow reviewer     # its durable console log
```

Day-to-day controls:

```bash
tauceti workers disable reviewer   # persist desired stopped state
tauceti workers enable reviewer    # and start it again
tauceti workers restart reviewer   # after its current round, without changing desired state
tauceti workers remove reviewer    # drop the definition and stop it
tauceti workers clear-halt reviewer  # after an identity halt; see below
```

## Editing the file directly

`workers add` cannot express every field, and it rewrites the file in canonical
form, dropping comments and hand formatting. To keep those, or to set a field
`add` does not cover, edit the file and apply it:

```bash
tauceti workers edit          # $VISUAL, else $EDITOR, else vi
tauceti workers apply --check # validate without reconciling
tauceti workers apply         # reconcile, starting a manager if needed
```

`workers edit` does not start a manager on its own; `workers apply` is the
explicit follow-up. A later `enable`, `disable`, `add`, or `remove` normalizes
the file again, so comments do not survive one.

A small configuration might look like this. The repository also includes
[`workers.toml.example`](../workers.toml.example).

```toml
version = 1

[[workers]]
id = "worker1"
enabled = true

[[workers]]
id = "worker2"
enabled = true
agent = "codex"
only = ["rebase", "review"]
ignore_quota = true
```

You can edit `workers.toml` while the manager is running. It reloads the file
each cycle. If your edit does not validate, the manager keeps the last good
generation, leaves running workers alone, and says so once:

```
tauceti workers: invalid configuration; keeping last good generation: ...
```

## Where the config lives

The first of these that is set wins:

| Source | Path |
| --- | --- |
| `tauceti workers --config PATH` | exactly that file |
| `$TAUCETI_WORKERS_CONFIG` | exactly that file |
| `$TAUCETI_CONFIG_HOME` | `$TAUCETI_CONFIG_HOME/workers.toml` |
| `$XDG_CONFIG_HOME` | `$XDG_CONFIG_HOME/tauceti/workers.toml` |
| macOS default | `~/Library/Application Support/tauceti/workers.toml` |
| otherwise | `~/.config/tauceti/workers.toml` |

`--config` belongs to `tauceti workers` itself, not to the action, so it goes
before the action name: `tauceti workers --config ./workers.toml apply`.

Writes take an `flock` on a sibling `workers.toml.lock`, then replace the file
atomically, so concurrent CLI and dashboard mutations serialize instead of
clobbering each other.

## `workers.toml` reference

The file supports two top-level keys. `version` is required and must be `1`;
`workers` is an optional array of tables and defaults to an empty array. Any
other top-level key is an error, as is any unrecognized field inside a
`[[workers]]` table. Duplicate ids are rejected.

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `id` | string | required | `[a-z0-9-]+`, at most 40 characters; namespaces the worker's state, checkout, review store, and logs |
| `enabled` | bool | `true` | Desired running state. `false` stops the worker without forgetting it |
| `agent` | string | `"auto"` | `auto`, `codex`, `claude`, `agy`, `kiro`, `deepseek`, or `minimax` |
| `github_account` | string | unset | GitHub login to select and verify for this worker. Independent of the agent account; changing it restarts the worker. Requires that account's stored gh credential or a matching environment token. A wrong login or a suspended account is an [identity halt](#identity-halt); a rejected credential is a wait that ends once it is fixed |
| `max_open_prs` | positive integer | `32` | Open-PR cutoff for roadmap authoring. CLI `--max-open-prs` and `TAUCETI_MAX_OPEN_PRS` also configure it. Science-account workers use `128`. |
| `github_state_url` | string | public Tau Ceti mirror | Shared GitHub state service. Clients use its newest available data, with direct fallback on unavailable coverage or transport. See [service operations](../services/github-state/README.md). |
| `github_state_token_file` | string | unset | Private client-token file for the service; installation credentials stay on the server. |
| `only` | string list | `[]` | Work phases: `rebase`, `bump`, `progress`, `fix-ci`, `fix`, `review`, `roadmap`, `lint-repair`, `overlap-scan`, `overlap-fix`. Empty means the automatic cascade. Set `TAUCETI_OVERLAP_BATCH_COMMITS` through `env` to override the calibrated 160-commit scan batch. `TAUCETI_OVERLAP_RECLAIM_DAYS` (default 5) sets when overlap-fix reclaims an issue from a stalled contributor PR. |
| `claude_billing` | string | `"subscription"` | `"api"` requires `agent = "claude"`; API mode bypasses subscription quota polling |
| `budget` | bool | `false` | Admit API sessions through the shared local grant ledger; active sessions are never cut off by funding |
| `anthropic_api_key_file` | string | unset | Private key-file path for API mode; otherwise use `ANTHROPIC_API_KEY`; never store a raw key in config |
| `sandbox` | string | `"host"` | `host` or `bubble`. Progress-report rounds always run on the host |
| `ignore_quota` | bool | `false` | Skip soft pacing. Provider hard limits still apply; an `auto` worker cannot launch with this enabled |
| `auto_refresh` | bool | `false` | Renew this worker's Claude access token when it expires, instead of parking until a human runs `claude`. Only safe when nothing else uses the same credential file — the refresh token is single-use. See [quota and pacing](quota.md) |
| `roadmap_only` | string | unset | The single roadmap area for roadmap rounds. `""` leaves the area to the agent; unset means a fresh random area each round |
| `roadmap_skip` | string list | `[]` | Roadmap areas to exclude. `roadmap_only` wins on overlap |
| `all_roadmaps` | bool | unset | `true`: rounds that choose their own area choose among every roadmap, not only the core ones. `false`: only the core ones, even when the manager's environment sets `TAUCETI_ALL_ROADMAPS=1`. Unset: as that environment says |
| `roadmap_targets` | string | unset | Absolute path of an operator [target list](target-lists.md). Roadmap rounds author only its open items whose prerequisites have landed, one claimed item per round. Owned marked pull requests also take priority within each existing maintenance/review stage. Several workers may name the same file |
| `roadmap_targets_fallback` | bool | `false` | With `roadmap_targets`, a round the list offers nothing [authors open work](target-lists.md#open-work-when-the-list-offers-nothing) under `max_open_prs` |
| `goal` | string | unset | Name of a [goal](target-lists.md#goals): roadmap rounds author from `goals/NAME-items.md` of the roadmap repository, as `--goal NAME`. Letters, digits, `_` and `-`. Blank means none, overriding a `TAUCETI_GOAL` the manager inherited; unset leaves both goal variables to the worker's environment. Exclusive with `roadmap_targets` |
| `goal_only` | bool | `false` | `--goal-only`: a round with no eligible goal item authors nothing instead of drawing one of the goal's areas. Requires `goal`. Whenever `goal` is set, even blank, the worker is launched with `--goal-only` or `--no-goal-only`, so `TAUCETI_GOAL_ONLY` from the manager's environment does not apply |
| `roadmap_extra_identities` | string list | `[]` | Extra GitHub logins whose claimed intentions count as this worker's own |
| `extra_roadmap_prompt` | string | unset | Operator guidance rendered into the roadmap prompt, steering target choice within the designated roadmap. Not blank, at most 4096 characters; other phases ignore it |
| `respect_claims` | bool | `true` | Whether to avoid intentions others have claimed |
| `reactions` | bool | `true` | Whether a contest re-review is claimed with a 👀 on GitHub as well as in the shared GitHub state directory; `false` keeps the claim only in that directory (`--no-reactions`); no effect on a Forgejo source, which coordinates with Git leases |
| `source` | string | unset | Supplementary repository directory or URL. Requires `roadmap` in `only` and a non-empty `roadmap_only` |
| `author_model` | string | unset | Exact authoring model. Requires an `agent` other than `auto` |
| `author_effort` | string | unset | Authoring reasoning effort for Codex, Claude, Antigravity, or Kiro. Requires an explicit `agent` |
| `pace` | string | unset | Pacing curve as `time%:budget%` points, for example `0:10,50:70,90:90`; rejected by `apply --check` if malformed |
| `pace_claude`, `pace_codex`, `pace_agy` | string | unset | Pacing curve for that provider's windows only, in the form `pace` takes and checked the same way. A provider without one follows `pace` |
| `stream` | bool | `false` | Keep the agent transcript in the console log instead of a separate file |
| `isolate_home` | bool | `false` | Force credential isolation for the id `default`; every other id already enables it |
| `restart` | string | `"always"` | `always` after any exit, `on-failure` after a nonzero exit, or `never`; explicit restart and re-enable still work |
| `env` | table of strings | `{}` | Extra environment for this worker's process tree, for settings with no flag of their own. Values must be quoted strings, names POSIX-portable, and the table at most 16 KB. The variables the worker sets itself (`TAUCETI_MANAGED`, `TAUCETI_LOG_FILE`, `TAUCETI_PARENT_PIPE_FD`, `TAUCETI_DATA_HOME`, and the runtime-status path) are rejected. **Not a secret store** — see below |

Each pacing field overrides only its matching environment variable. An inherited
`TAUCETI_PACE_CLAUDE` still takes precedence over `pace`; use `pace_claude = ""`
to clear that override and follow the global curve. The same rule applies to
Codex. `workers status` shows the running worker's captured effective curves;
stopped workers and pending definitions show configured curves before inheritance.
API-billed workers reject subscription pacing from the `env` table and pacing
fields during configuration validation. Inherited settings are rejected in the
child before credentials are created, so the viewing shell's environment cannot
invalidate other workers' configuration.

The manager fingerprints each definition. It stops a worker when `enabled`
becomes false and restarts an enabled worker when any other field changes,
without disturbing unchanged workers. Like `workers restart`, a changed
definition takes effect after the worker's current round finishes, never by
killing it; disabling or removing a worker stops it at once.

### Identity halt

Each selected source with a configured identity is asked which account its
credential belongs to before the loop starts and once at the start of every
round, one request each time: GitHub's `GET /user` for a worker with
`github_account`, and the Forgejo source's `GET /api/v1/user` for a worker with
`--forgejo` and `TAUCETI_FORGEJO_USER_ID` in its environment. `workers.toml`
has no source selection yet, so a managed worker is checked on GitHub only.
Two answers stop the worker until a person intervenes:

| Reason | GitHub's answer | Forgejo's answer |
| --- | --- | --- |
| `<forge>:identity-mismatch` | A login other than `github_account` | A native user ID other than `TAUCETI_FORGEJO_USER_ID` |
| `github:account-halt` | HTTP 403 stating that the account is suspended or locked | (none) |

`<forge>` is `github` or `forgejo`. The worker writes the reason, the forge, a
description naming the forge, and the time to `state/<worker-id>/halt.json`:

```json
{"reason": "forgejo:identity-mismatch", "forge": "forgejo", "detail": "Forgejo https://git.example.org: expected user 3, but the credential belongs to other (user 4); point TAUCETI_FORGEJO_TOKEN_FILE at a token for user 3", "at": "2026-11-11T03:09:11Z"}
```

It exits with status 84. Its loop ends without backoff or another round, and
the manager leaves it stopped under every `restart` policy. A round also
reports its halt to the loop over a pipe of its own, so the loop stops even
when the file could not be written (a full disk, say); a later start then
checks the forge again. A round that exits 84 without reporting a halt or
leaving that file (an agent or the review engine can use the status too) is an
ordinary failed round. The status record
carries `state = "halted"`, `halt_reason` (the reason above) and
`failure_reason` (the description); `workers status` shows the worker as
`halted` with that reason. While the file exists, `tauceti work` for that
worker id exits 84 again before it reads a credential or contacts either forge.
Once the account is in order, read and remove the record, then start the
worker:

```bash
tauceti workers clear-halt reviewer
tauceti workers restart reviewer
```

`workers clear-halt` removes the record the worker reported in its status when
it halted, provided that status came from a manager running the same
configuration file; the record may lie under a data root inherited from the
manager's launch environment; otherwise it runs `tauceti work --worker-id reviewer --clear-halt`
with the worker's own `conf` and `env`. For a worker the manager does not run, use
that `work` command directly.

Rate limits, other GitHub 403 responses such as a missing scope or SSO
enforcement, server errors, and network failures are not halts. On GitHub,
before the loop they are retried or waited out, and one that persists is an
ordinary failure; at the start of a round the round proceeds on the loop's
earlier verification. On Forgejo the round proceeds and discovery reports the
source unavailable, but no Forgejo work runs as anyone else: binding the source
for execution compares its actor with `TAUCETI_FORGEJO_USER_ID` again and halts
on a different user, and the round's Git credential helper and `gh` and claim
wrappers use a private copy of the token it verified, so a token file replaced
during the round is not used until the next round checks it. A halt belongs to a worker id, so a start that fails before
`work` has auto-assigned one exits 84 without writing a file. A source without
a configured identity is never checked or halted.

A rejected credential is not a halt, since logging in again or replacing the
token fixes it without anything to clear: an HTTP 401 from either forge
(`<forge>:invalid-credentials`), or an HTTP 403 from Forgejo
(`forgejo:forbidden`). Forgejo answers `GET /user` with 403 for a suspended, login-prohibited or
unactivated account and also for a token without the `read:user` scope, and
the worker cannot tell these apart, so a Forgejo 403 waits rather than halts.
A round that gets one of these answers exits 85 with `state = "waiting-auth"`,
`auth_reason` (the reason above) and `detail` (the description) in its status;
`workers status` shows the worker waiting for a forge to accept its
credential. The loop then rechecks without starting a round, after 60 seconds
and doubling to at most 15 minutes, each recheck one request per configured
forge. GitHub's credential is looked up afresh on each recheck (the account's
stored `gh` login, or the token the worker was launched with), and Forgejo's
token file is read again, so a fixed credential resumes the worker within 15
minutes. A `work --loop` that gets one of these answers before its first round
waits the same way instead of exiting. A wrong account or a suspended GitHub
account found while waiting is a halt as above.

A worker with `--no-github --forgejo` still uses GitHub for shared coordination
(author target leases, the review archive, roadmap issues), so with
`github_account` it is checked and halted on GitHub as well; that coordination
then uses only the verified `github_account` credential, never `gh`'s active
login. Without `github_account` it uses `gh`'s active login, unchecked, as
before.

`env` exists for running one worker differently from its peers when the
difference has no flag: an A/B of a build setting, for instance. It is part of
the fingerprint, so editing it restarts that worker and leaves the others alone,
and both `workers status` and the dashboard name the variables it sets, so the
odd worker out is visible rather than mysterious.

Put no secrets in it. The values are stored in plain `workers.toml`, and the
whole worker definition is handed to its runner on a command line, where any
process running as you can read it. Credentials belong in the provider
mechanisms `tauceti` already uses (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`,
`KIRO_API_KEY`), which keep them in files rather than argv. Status output prints
only the variable names for the same reason.

Every worker enables `LAKE_ARTIFACT_CACHE=1` and
`LAKE_RESTORE_ARTIFACTS=1` by default. The second setting belongs with the first:
with the artifact cache writable, Lake may keep a build product in its store
instead of the build directory, and TauCeti's audits (`lake exe axioms`, `lake
exe module-system`) resolve `.olean`s through the Lean search path. Restoring the
copy keeps them working, and measured on a 1500-declaration module, returning to
a previously built state still fell from 4s of recompilation to 0s of restore.
An explicit value in a worker's `env` table overrides either default.

The trade is disk: old build generations remain in the store, and Lake supplies
no selective eviction — `lake cache clean` empties it all or nothing. TauCeti
records the toolchain on canonical `main` for each worker and clears that
worker's default Lake cache when the pin changes. The first observed pin only
seeds that record. Worker-private build/cache generations also expire after
72 hours and are recycled at the next round boundary, even when a worker keeps
completing short rounds. An operator-supplied external `LAKE_CACHE_DIR` is never
deleted automatically.

### Shared artifacts and storage cleanup

Private generated data is recycled after 72 hours at an ordinary round boundary,
under the worker's existing round lock. Storage age does not terminate rounds;
configured deadlines and owned-process-group cleanup continue to apply. Cleanup
requires no PID namespace or containment marker/proof. An active, mounted or
uncertain candidate is skipped locally and retried later, without pausing other
cleanup or worker progress.

`tauceti cleanup --dry-run` reports eligible generated paths without changing files
or stopping processes. Space-pressure snapshot collection may stop earlier in a
real run once headroom recovers; candidate counts do not estimate reclaimed bytes.
`tauceti cleanup` performs reclamation. Both discover retired
workers from local storage, without GitHub requests. A live loop recycles its own private cache generation under its round lock;
the hourly collector skips that loop's workspace whenever its instance-lock file
is open and never takes that lock itself. Rounds are all-or-nothing: whatever an agent pushed is
on the remote, and anything unpushed is discarded with the round's checkout, so an inactive
checkout is removed in full once it is idle. Uncertain candidates (a live process using the tree,
a mount inside it) are skipped while unrelated work continues.
Credentials, review outboxes, usage journals and budget accounting are preserved. Existing installations get one 72-hour grace
period when their generation marker is first recorded, including checkout removal.
Without local process-file observations, diagnostic candidates are skipped; private
cache recycling can still run at the worker's own safe boundary.

Cleanup also expires closed diagnostic `.log` files, inactive verification attempts,
and unused immutable Mathlib snapshots in an existing login-wide pool after three
days. Snapshot GC uses existing reader leases; cleanup does not create an absent
pool or enable sharing. The default Mathlib archive pool now lives under the TauCeti-owned build-cache root
and is collected too. Operator-selected external caches and the old interactive
`~/.cache/mathlib` directory remain outside the collector.
Default session logs rotate daily even while a loop keeps running, without
redirecting helpers' result pipes or files. Diagnostic age is based on last write;
private workspace age is a generation timestamp, not dependency file modification time.
A partially blocked recycling attempt starts the next generation for other caches;
interrupted deletions retry without removing a younger replacement. Closed logs
and inactive verification attempts are collected even while the worker's round lock
is held, using their own open-file checks, leases and pending references.
Cleanup also removes this user's `local-checks-`, `local-dot-notation-`, `local-guard-index-`,
`local-shims-` and `tauceti-scripts-` directories in the temporary directory that carry no owner in
their name, once untouched for three days and unused by any process, oldest first. TauCetiTools before
22 Dec 2026 left these behind whenever a check was terminated; its current sweep removes only the
owner-named directories it now makes.

`tauceti cleanup --release-pool` frees the shared build pool on purpose, for an operator who
needs the space back now rather than when the automatic collector would let the pool's working set
go (critically short space, or 72 hours). It runs only on Linux, on the pool the invoking
environment selects (`TAUCETI_BUILD_CACHE_ROOT`, else the login user's), and refuses, dry run
included, unless that path is canonical (no `..` or symlink) and names a directory this user owns
with its ownership record, whose `entries`, `artifacts`, `archives`, `locks` and canonical store
directories are not symlinks. Every round, between-rounds relink and automatic collector holds
the pool's admission lease shared: `builds.release.lock` beside the pool and, once the pool is
owned, `locks/release.lock` inside it. One that cannot make the lease for a reason of its own
(not the path's, which stops a release too) does not use the pool. A real release takes the
lease exclusively, with the collector locks of every data root and the `round.lock` and build-tree
lock of each of the pool's workers, and holds them all until its last deletion. Under them it
checks the pool's ownership, identity and membership again. Meanwhile a loop's
round waits as for `round.lock` and then yields to its next selection, and a relink waits for
the next pass. The release is refused, with nothing deleted, if any of those is held, or any
discovered worker's `round.lock` or build-tree lock is open. No process is signalled. The pool's
workers are those whose last round recorded this pool (`build-pool.json` in its state directory,
with the pool's inode, which its recorded path must still name); a worker with no record, or whose rounds use another pool, keeps all of its data and is listed
under `skipped_workers`. Otherwise it deletes the pool's idle workers' checkout build trees and
Lake stores, as the collector does below the low-water mark, but not a tree another discovered
worker also claims, nor the deletions an earlier run staged. It then deletes every pool entry whose data nothing else links, working set
included, together with its own canonical object: only the inode the entry held, never through a
symlinked directory. An entry with a staged deletion beside it, or with a mount inside it, stays. It uses the collector's entry locks and open-file checks. It reports
`freed_bytes` across the filesystems involved. An entry whose outputs a remaining path still
links stays, counted as `linked_outside_pool`. Other canonical objects, staging and Mathlib
archives are left to the automatic collector, which also walks the pool afresh on its next run.
The next round on the host downloads its build again.

It deletes only three kinds of path (`retention.RELEASE_KINDS`): a checkout's `.lake/build` (in
place or parked between rounds), a worker's default Lake store, and a pool entry. A path with a
symlink anywhere on the way never qualifies. It never touches checkouts, their sources or
`.lake/packages`, or review clones. `--keep PATH` (repeatable) keeps a tree, store or entry that is
that path, lies inside it, or contains it; keeping a checkout also keeps its parked build tree. A
`--keep` path that does not exist or matches nothing is refused. `--dry-run` takes no lock and
deletes nothing. It lists every path it would consider, with its kind and allocated bytes, then a
total, and lists the kept paths, the skipped workers and any workers that would block a real run. Files hard-linked between listed paths are
counted in each, and an entry a kept path links will stay, so the total is an upper bound.

On Linux, `tauceti cleanup --install-timer` installs a persistent hourly systemd
user timer at low CPU/I/O priority, including a catch-up run after downtime. It is
scoped to the selected project's storage roots; it does not discover other projects
from worker configuration files. There is no macOS cleanup schedule in this change;
private cache generations still recycle at round boundaries there. Installing the Linux
worker service installs this timer too; existing services can install it separately
without restarting workers. Cleanup uses one collector lock and resumes interrupted
directory deletions. Directed pressure requests prefer private
artifact archives and prefer workers without active rounds.
If every worker is busy, one is still selected for reclamation at its next safe boundary.
A loop's round keeps its worker's default Lake store under such a request, and a store's bytes
select only a worker seen with no loop running: a loop's next round would fetch the whole store
again. The store's
own cap, critical headroom and an expired generation still clear it, and so does pressure on
a worker with no loop running.
Ordinary pressure preserves young build trees; below the low-water mark the collector deletes idle
workers' build trees itself (see below). At critical headroom, workers retain their
independent emergency reclamation at safe round boundaries, including throughout the existing
headroom hysteresis band; a missing collector or damaged request cannot suppress that path.
A concrete out-of-space error during cache preparation also
unlinks closed diagnostics before the existing single retry, without synchronously
archiving source or recursively collecting other workers' workspaces. Further failures follow normal
worker backoff. Byte and free-space thresholds also trigger collection before the age limit.
Removing the worker service leaves the cleanup timer installed so retired workers
can still be reclaimed. To remove that schedule explicitly, run
`systemctl --user disable --now tauceti-cleanup.timer`.

The last cleanup result (counts, at most 100 sample paths per category, failures and
remaining free bytes) is included in prepared activity data. Reading status does not
scan storage or contact GitHub. Shared Mathlib rollout remains off; this collector
does not change its policy or complete the natural rollout gates in #311.

Host preparation downloads CI metadata into a fresh temporary Lake cache, expands verified
archives into the machine pool, and populates each worker's private native Lake cache.
Unchanged artifacts can then be restored by Lake without repeated decompression. Publication
checks archives and extracted files with the selected Lean toolchain's own content hash.
Mutable output/revision metadata is copied, while immutable artifacts use hard links where
possible. Recompilation unlinks outputs before replacing them. Unsupported toolchains,
contended entries and unavailable shared storage use ordinary private caches automatically.
Full-project verification and Lake's build-input invalidation remain enabled.

Each preparation decodes the fresh download mappings once and reuses them through transfer
and expansion. Private metadata is checked again on the next preparation; there is no
persistent readiness marker. Hydration writes only changed mappings and missing artifacts.
Archive seeding links only the archives named by a few pooled revision maps: the nearest
two on each history walk the fetch makes (from `HEAD` and from the base branch) and the four
newest. Without git history or any such map it links every pool archive, as before. Lake
still selects the revision; an archive the hints miss is a download, never a wrong output.
Seeding skips duplicates, and an archive removed concurrently by pool collection
is an individual cache miss for Lake to fetch. Native fetch arguments and Mathlib snapshot
keys/inventory checks are unchanged.

Rounds on one host take turns to seed and fetch (a flock on the pool's
`locks/fetch-*.lock`), from seeding until the round has published its revision maps; expansion
is not part of the turn. A round that waits then seeds from the archives other rounds' download
directories list in their `shared-archives.json` (Lake's verified downloads and pool seeds, never
a private archive), so two rounds released together, as by the end of a shared Mathlib build, do
not each download the same archives. A turn still held after 30 minutes is passed by, and the
waiter fetches beside it as before.

A worker's build tree outlives its rounds, so it can hold modules an earlier round compiled
locally. When CI has published outputs for the same input hash and they differ from the
local ones, Lake would still trust the local trace. Locally built bytes need not match CI's,
and every module downstream would then miss the cache and compile locally. After hydration,
preparation therefore removes each such module's trace (and its `.hash` sidecars), and Lake
restores CI's outputs by hard link. Modules CI has not published are the agent's own work and
are left alone. The receipt counts `ci_disagreeing_traces`, `ci_disagreeing_removed` and
`ci_disagreeing_skipped` (deferred because a file was busy).

Most preparations have nothing to expand, yet each ran `lake cache get` twice (the branch, then
main) at about a minute of CPU each, only to rewrite mappings the host already had. A fetch's
effect is fixed by the revision map it picks, the archives that map names and the mapping form
Lake writes for a row. So when the map Lake would pick is already in the round's download
directory (with `--rev`, that revision; without, the first commit on `git rev-list HEAD -n
<max-revs>` with a map there), every archive it names was seeded there, every local-path dependency
exists, and a real fetch for the same workspace configuration (lakefile, `lake-manifest.json`,
`lean-toolchain`, `.lake/package-overrides.json`, Lake executable, `ELAN_TOOLCHAIN`, Lake
configuration and command shape) recorded its mapping form under the pool's
`fetch-reuse/` in the last 12 hours, preparation answers the fetch itself and Lake does not run.
Without `--rev`, Lake asks the service about each commit above that first map, so a fix branch,
whose own commits CI has usually not published, would always run Lake. Preparation instead asks
the service the same question, last and only once everything local qualifies: the same `curl`
command Lake runs, in the checkout with the fetch's environment, at the revision-map URL Lake
logged for this configuration (kept in the record, and used only while its toolchain scope names
the toolchain elan selects for the checkout). Only when each of those commits (at most 32, within
60 seconds in all) gets a 404, which Lake reads as "no map", is the walk answered from the nearest
mapped ancestor. Any other answer, including a published map or an error, runs Lake. These
answers are not remembered between rounds.
Anything else, including any error, runs Lake as before, and a real fetch re-records. Answered
mappings enter the manifest exactly as Lake's would; a later real fetch in the same round still
writes after them. The receipt counts `fetch_reused`; `TAUCETI_CACHE_FETCH_REUSE=0` turns it off.

Agents do not fetch TauCeti's cache themselves. Run with the worker's private `LAKE_CACHE_DIR`,
`lake cache get` would rewrite every mapping preparation expanded back to its archive, Lake would
unpack a private copy of each module it then builds, and the next preparation would rewrite the
mappings again. Once preparation has fetched for the checkout and current main, the agent gets
`TAUCETI_PR_CACHE_INSTALLED=1`, and its `lake` wrapper (`scripts/lake-guard.py`) answers
`lake cache get` as done without running Lake. A round whose workspace the worker could not load
(left to the agent to repair) gets no marker, and the agent's own fetch runs as before. Outputs a
rebase needs from a main commit newer than preparation's are built locally.

#### Waiting for a matching TauCeti cache

`lake cache get --max-revs=N` installs the newest published revision in the last N commits.
When CI has not yet published a commit that changed dependencies (a Mathlib bump, say), that
revision predates the change, none of its outputs apply, and the round would compile all of
TauCeti, which cannot finish within the round limit. Host agent rounds (roadmap, overlap-fix,
and the PR rounds fix, fix-ci, rebase, bump and lint-repair) therefore check the cache before
the agent starts. The revision Lake installed is the first commit in `git rev-list HEAD -n N`
whose revision map is in the round's download directory, which is the same rule Lake follows
(maps seeded from the pool included). Its `lake-manifest.json` package revisions and
`lean-toolchain` are compared with the checkout's dependency files as prepared. A rebase round
prepares with main's files, so main's cache is the one it needs. For a PR round, the main
revision fetched alongside also counts. If either matches, the round proceeds. A fallback with
the same dependencies is logged as a same-dependency fallback and only the commits in between
rebuild.

Otherwise the round ends as `waiting-build-cache` (exit 79): no failure, no attempt charged,
downloaded and hydrated outputs kept, and the worker selects other work after 5 seconds.
`tauceti workers status` shows the state, the commit and the recheck time. The round writes
`<pool>/cache-waits/<commit>-<dependencies>.json`, keyed by the head and the dependency files it
prepared, with a retry time five minutes ahead. It records the stage and the revision whose map
would serve those dependencies: the head for its own, main for main's (a rebase round). Until the
retry time, other workers on the host skip the same stage on that head, and skip roadmap and
overlap-fix while a wait on main is recorded (roadmap reports `waiting-build-cache` itself, since
it is the last candidate). A fix of a head whose rebase is waiting is not held. At most every
30 seconds per host, a selecting worker sends an anonymous `HEAD` request for that revision's
map, `<TAUCETI_CACHE_REVISION_URL>/TauCetiProject/TauCeti/tc/<toolchain>/<revision>.jsonl`, with
the prepared toolchain mangled as Lake does (`leanprover--lean4---v4.36.0`); a 200 removes the
wait. When the retry time passes, the next round to select that work claims the check for two
minutes, together with its own later candidates, and goes through. Only cache preparation
re-arms the retry time, so a round that claims and then declines lets the claim lapse for the
next one. A successful check on main clears every wait on main. Any error reading or writing
markers, or probing, lets work proceed, including the round that could not record its wait. A marker
that exists but cannot be read is left alone rather than restarted. At most once an hour per
host, selection deletes every marker whose first wait is more than seven days old, whatever its
head or stage; released PR waits are kept until then, so a spent grace is not granted again.

A wait older than an hour logs one warning per host and commit, naming the URL CI should have
published. Rounds on main wait without limit: main always gets a cache, and building anyway
only occupies the host. A PR whose own head changes dependencies relative to main only gets a
cache once CI builds that PR, which may never succeed, so after two hours of waiting its rounds
proceed on the fallback cache as before, letting the repair agent work on the PR. Bubble rounds,
bump attestation and the queue's repair service do not wait.

The existing pool status receipt also records mapping/seed/install counts and per-phase
elapsed and CPU seconds for seeding, fetching, transfer, expansion/hydration, and Mathlib
view preparation. CPU includes the preparator and reaped children. Phases can be nested,
so their durations must not be added together. These measurements never control admission.

The pool defaults to `~/.cache/tauceti/builds` under the login user's home. Configure
`TAUCETI_BUILD_CACHE_ROOT` before installing services to use another filesystem;
`TAUCETI_SHARED_ARTIFACTS=0` disables expanded-artifact sharing. Explicit Mathlib/Lake
cache overrides are preserved. Only directories carrying a valid TauCeti ownership record
are collected; an arbitrary nonempty directory is never adopted or deleted.

Every round works in a linked worktree (a host opts out with `TAUCETI_ROUND_WORKTREES=0` in
its `workers.toml` `env` table) of one bare host clone,
`<state>/host-repositories/TauCeti.git` (override with `TAUCETI_HOST_REPOSITORIES`). The worktree
sits at the worker's usual checkout path, detached at `origin/main`. Each worker keeps its worktree
(one per host clone it uses) across rounds. Under `host-repositories/TauCeti.lock` a round only
fetches the host clone (at most once a minute), repairs its config and, on a worker's first round,
adds the worktree. Outside the lock it then resets its own worktree, trusting nothing the last round
left. The worktree's `.git` and its registration in the host clone must name each other. Git state
a killed round left goes (a stale `index.lock`, a rebase, merge, cherry-pick or bisect in progress,
a merge autostash, a sparse-checkout file). Every nested `.git` goes. So does every file whose
inode changed after the last reset (by ctime, which cannot be set back; each reset's time is kept
in `<state>/worktree-resets.json`). Then a forced detached checkout of `origin/main` writes only
the files that differ, and every untracked or ignored file except `.lake` is deleted. An index
that marks files skip-worktree or assume-unchanged, or a tree with no reset on record, is rebuilt
from `origin/main` instead, writing every file. Sparse-checkout settings in the shared config are
cleared with the other unsafe keys. A `.lake` that is not a real directory is removed, never
followed. A worktree that cannot be reset is removed and added afresh under the lock; if Git
cannot find its registration, the directory is deleted and the registration pruned. Anything unpushed is
discarded by the worker's next reset. The log line `worktrees: reset` or `worktrees: added` gives
the host lock wait and the total preparation time. On its first round each worker deletes its old
permanent checkout. Shared Git config that could run code for every
round (hooks, fsmonitor, filters, aliases, credential and URL rewrites, includes) is cleared at each
round. A retired worker's worktree is deleted with its other state by retention, and the next round
on the host prunes Git's record of it; that includes its per-source checkouts
(`<state>/sources/<id>/checkout`), whose caches retention now also evicts under storage pressure.
Set `TAUCETI_PERSISTENT_WORKTREES` the same way for every worker of a host: a worker with it off
removes other workers' idle worktrees as crashed ones (their next round adds them again).

`TAUCETI_PERSISTENT_WORKTREES=0` returns to a fresh worktree per round: the worktree is removed at
round end with anything unpushed in it, its `.lake` waits beside it as
`checkout.lake-between-rounds`, and a crashed round's worktree is removed by the next round on the
host once its worker's round lock is free. Turning `TAUCETI_ROUND_WORKTREES` off again is safe: the
next round finds a worktree of a clone it does not manage, removes it, and clones an ordinary
checkout as before.

Each TauCeti build output is stored once per host as a canonical object that every checkout hard
links. Before the agent starts, a round only checks that hard links work in the agent's namespace;
if they do not, the agent is not started, because Lake would silently copy. After the agent exits,
the round only confirms that no Lake or Lean process still names the checkout and leaves the
relinking to the between-rounds pass. Where no such pass will follow (it is turned off, or the
round did not take the build-tree lock), the round relinks what its agent built itself
(`TAUCETI_RELINK_BUDGET_S`, default 180 s). The full pass,
which also sweeps the worker's private Lake store and deletes setup files, runs between rounds in a
child of the worker's loop, on the `.lake` the round left (in place, or parked beside a removed per-round worktree). It
runs at `nice` 10 for at most `TAUCETI_BACKGROUND_RELINK_BUDGET_S` (default 900 s) and resumes from
its cursor next time. It holds `<state>/build-tree.lock` while it works. The next round takes that
lock before it prepares any checkout: it asks the pass to stop at its next file, and kills it after
20 s. Retention takes the same lock before deleting the worker's caches.
`TAUCETI_BACKGROUND_RELINK=0` turns the between-rounds pass off, leaving only the round-end pass.
It runs only on Linux. A round marks its tree in use (`.lake/.tauceti-round-in-progress`) before
its agent starts, and its round-end pass clears the mark once the agent's processes are gone. A
round that is killed, or whose agent's cleanup is incomplete, leaves the mark: no between-rounds
pass touches that tree, and the next round runs the full pass before its agent, as rounds did
before.

The collector measures allocated bytes across shared and worker-private caches, counting
hard-linked inodes once. Its eviction target defaults to 25% of filesystem capacity;
`TAUCETI_CACHE_MAX_GIB` sets an explicit target instead. Pressure collection begins when
that target is exceeded or free space falls below 15%, and aims to restore 20% free space. On large
disks these reserves are capped at 40 and 60 GiB free, but never below 2.5% and 3% of the disk: on
a 3.5 TiB host collection starts below about 89 GiB free and stops at about 107 GiB, above a 60 GiB
host disk alarm (decision 411). The start reserve grows only on disks over 1600 GiB, the stop
reserve over 2000 GiB.
The pool also keeps a free-space floor, 100 GiB by default (`TAUCETI_CACHE_FREE_FLOOR_GIB` sets it
for a host, `0` turns it off; the default never exceeds 15% of a small disk). Below it, pool
collection is urgent, a running collection turns urgent as soon as free space falls below it, and
urgent collection stops once free space is back above the floor (or above the fixed 60 GiB stop
reserve or the start reserve, where either is higher); with the floor turned off it stops at the
stop reserve as before. Urgent collection keeps the pool's working set: the entries reused since 6
hours (`WORKING_SET`) before the last hydration that completed began, or before a hydration still
under way began, or before the completion that preceded it began, if earlier. Each hydration records itself under the pool's `hydrations/` while it
runs and in `hydrated.json` once complete; without that record (an older runtime) the window counts
from the most recent reuse, or from the one before it while that is under an hour old; so it does
also while a hydration that began before the first recorded completion is under way. A short lock
(`hydrations/.lock`) covers each record's publication and removal and the collector's reading of
them, never the hydration itself. Deleting the
working set frees space only until the next round downloads it again (chungus2, ref 571: about 58
GiB). It goes, oldest first, only for the size cap as a full inventory in the same run measured it,
for entries past the 72-hour expiry, or when free space is critically short: below 20 GiB, or while
admission's critical latch is set, until free space is back over the 40 GiB low-water mark at which
the latch releases. The canonical sweep that follows rechecks free space and the cap after each
eviction and every 5 s, counting expired leases it removed, and stops evicting objects a checkout recently recorded once urgent collection would
stop. The cleanup report counts the entries kept for the working set (`working_set_kept`) and the
young entries skipped because other names link all of their data, so deleting them alone would
free nothing (`no_reclaimable_payload`). The
collector runs hourly, while rounds keep storing builds in between (on a shared 3.5 TiB host the
pool grew by 20 to 30 GiB per hour), so the places where builds enter the pool check the floor too:
preparation that expanded CI archives and a round-end relink that published objects only ask the
collector to run (one statvfs above the floor), and the between-rounds child, which nobody waits
for, once it has let the build-tree lock go also evicts the canonical objects no checkout, private
store or open file uses, keeping names a checkout recorded at its last relink. It stops once free
space is back above the floor or after 60 s, runs at most once per 2 minutes per host, and leaves
lease and sidecar housekeeping to the collector.
Each such prune logs `build cache floor: pruned N unused objects, X GiB ...; free A -> B` and
records its numbers in `canonical-v1/floor-prune.json`; each cleanup report's filesystems show
their `floor_bytes`.
The full measurement walks every name in the shared pool and in every worker's build trees, which
keeps their filesystem metadata cached, so collections in between reuse the last one, grown by the
device's growth since. A full measurement runs every 12 hours (`TAUCETI_CACHE_INVENTORY_HOURS`),
at once when free space nears 20% (at most 60 GiB, on every disk size) or growth may have crossed the target, and, once one has found
the target exceeded, again for the target alone only every 6 hours
(`TAUCETI_CACHE_CAP_INVENTORY_HOURS`): where workers' own build trees hold most of the bytes,
deletion cannot meet the target, and walking again every run only confirms it. The cleanup report's
`inventory` field shows which kind each run did, with the names walked and the walk's seconds.
Entries use explicit last-reuse timestamps. Unused entries expire after 72 hours; abandoned
publication/download staging can be removed after four hours when its publisher lock is free.
After pool eviction, the collector can request private-store reclamation from one older worker
with substantial unused artifacts. This runs at an ordinary round boundary, keeps the current
build tree warm, and has a 12-hour per-worker cooldown. Live build artifacts are protected;
a target larger than the reclaimable data does not trigger a fleet-wide cache wipe.
Below 15% free space (at most 40 GiB, on every disk size, where admission's critical latch holds
new rounds back), the collector first deletes, for every worker with no round running, the
`.lake/build` of each of its checkouts (in place or parked between rounds) and its default Lake
store; dependency checkouts in `.lake/packages` stay. A worker counts as idle when no process has
its `round.lock` open and the collector can take that lock and the worker's build-tree lock. A
checkout any process uses (a working directory or open file anywhere in it or its parked `.lake`)
keeps its trees and the worker's Lake store; so does a tree with a mount inside, or one two
configurations claim. Only the free space of a tree's own filesystem decides, and this is Linux
only. The locks are held only to rename each tree aside, beside its checkout (`*.idle-reclaim.retention-deleting`),
so a loop's next round waits at most seconds, and then prepares a cold tree (rehydrating from the
pool or remote cache, or rebuilding). The staged trees are deleted within half of the
collection's time, leaving pool deletion the rest; the next run finishes any remainder. While idle checkouts link the
pool's files, deleting pool entries frees nothing (chungus2, 22 December 2026: 135 of 160 GiB in
the pool was also linked from idle checkouts, and a collection deleted 10,657 entries for 0
bytes); once the trees are gone, pool collection deletes those entries. The cleanup report's
`idle_build_trees` field lists the workers and the bytes their trees freed. Still below that mark,
the run does no full inventory (`inventory.mode` `skipped`), since deletion does not need one,
nor does it use an estimate from an inventory that counted the deleted trees;
between it and the 20% (60 GiB) walk trigger, a walk that missed its deadline is retried only after
the usual growing pause rather than every run.
Mathlib's own `cache clean` runs at most daily in the private archive store, removing stale links
for dependency trees no longer in use so those archives cannot be perpetually re-promoted.
Review scratch (`<worker state>/review-work/review-*`) is deleted when its review ends, except a
directory holding rendered output that awaits reconciliation. Review engines before durable
publication left such output with neither a publication receipt nor a review context, which no
recovery can use, so it was kept for ever with its review inputs (about 50k files). The cleanup
command removes those inputs (`code`, `mathlib`, `roadmap`) once the run finished and its last
record is 7 days old, oldest first, at most 8 directories per command
(`TAUCETI_ABANDONED_REVIEW_WORK_PER_RUN`; `0` keeps them) and within 3 minutes, still only when no
process uses them. The rendered output itself (the plan, scoreboard and thread bodies) stays. The
cleanup report's `abandoned_review_work` field counts the directories trimmed.

### Pruning each worker's Lake store

Every preparation writes a private `outputs/TauCeti/<input hash>.json` mapping for each module a
newer main revision changed (about 18k a round on tauchonki), so without pruning a worker's store
reaches hundreds of thousands of mappings, one inode each, before its 3-day generation recycle.
Holding `<state>/build-tree.lock`, the between-rounds child prunes the worker's default store
(`tauceti_worker/lake_prune.py`), before its relinks, or after them for one window when the next
round stopped the last prune. At most 2 workers of a host prune at once (`TAUCETI_LAKE_PRUNE_SLOTS`). It keeps a TauCeti mapping that a module
trace of one of the worker's build trees names (in place, or parked even without its checkout), that a pool revision map the
next preparation can fetch lists (the nearest published revisions on each tree's HEAD and base
branch walks, and the 4 newest maps, `TAUCETI_LAKE_PRUNE_REVISIONS`), that is younger than 2 hours
(`TAUCETI_LAKE_PRUNE_GRACE_H`), or that Lake built locally less than a day ago
(`TAUCETI_LAKE_PRUNE_LOCAL_AGE_H`; a builder's next round on that PR restores it). Other TauCeti
mappings are deleted; other packages' mappings are left alone. Once no mapping is left to delete,
and at most every 6 hours (`TAUCETI_LAKE_PRUNE_ARTIFACT_HOURS`), it deletes artifacts that no
remaining mapping and no tree output names and that nothing linked or changed in the last 2 hours.
A pass deletes at most 50,000 names (`TAUCETI_LAKE_PRUNE_PER_PASS`) in 120 seconds
(`TAUCETI_LAKE_PRUNE_BUDGET_S`, for each of the two deleting phases, after it has read what to keep), stops when the next round
wants the tree, and the next pass resumes after the last name it examined; after a pass that left nothing to delete, passes rest for 30 minutes
(`TAUCETI_LAKE_PRUNE_REST_MIN`). It skips a worker with no pool revision index, a pass whose revision
walk fails (an absent base branch is not a failure), that cannot list a build directory or whose build tree moves while it reads the traces, a tree a round was interrupted on in the last day, or a Lake or Lean process naming a tree, and never touches an operator-supplied
`LAKE_CACHE_DIR` or a store reached through a symbolic link. `TAUCETI_LAKE_PRUNE=0` turns it off.
With `TAUCETI_PERSISTENT_WORKTREES=0`, a released worktree has no Git history to walk, so only its
traces and the newest maps protect its mappings. The last pass's counts, including
`mappings_left`, are in `<worker state>/lake-store-prune.json`; while that pass left work
(`incomplete`), the between-rounds child runs after each round even when no relink was requested.
Artifacts wait while any package's `outputs/` directory is a symbolic link. A pruned mapping only costs a cache
miss: a preparation that fetches it hydrates it again from the pool, or Lake rebuilds the module.

### Capping each worker's Lake store

Lake never evicts from its artifact store, and a worker's store is private (it is not safe to
share: Lake rewrites `outputs/` mappings in place, and other workers must not restore a PR's
outputs another worker's agent built). Most of a store is hard links into the host's build pool,
which cost nothing, but the rest grows: outputs Lake copied because a hard link could not cross the
shared-Mathlib overlay, what agents built, and pool artifacts the pool has since evicted, which the
store's links keep on disk. On a host whose disk is shared with other work, set a cap:

```json
{"cap_gib": 12}
```

in `lake-store.json` in the workers state directory (`~/.local/state/tauceti/workers/` on Linux),
or `TAUCETI_LAKE_STORE_CAP_GIB` in the environment, which overrides the file; `0` or `off` means no
cap, the default. At a round boundary, at most every 30 minutes, retention measures the bytes of
inodes whose every link lies in the worker's default store (what deleting it would free), in a walk
bounded to 60 seconds. Past the cap, it deletes the store as the pressure path does, keeping the
warm build tree; the next preparation links the pool's artifacts back in. The result is recorded in
`<worker state>/lake-store-size.json`. `lake-store` and `round-storage` are reserved worker ids,
so these policy files are never listed as workers. An operator-supplied `LAKE_CACHE_DIR` is never
measured or deleted. The cap bounds the store between rounds, not within one: a cold worker's first
round can still write several GiB before the next boundary.

Below 5% free space (at most 20 GiB), new rounds enter `waiting-storage`, without consuming repair
attempts or escalating failure backoff. Existing rounds continue; admission resumes automatically
above 15% free (at most 40 GiB, on every disk size). The existing cleanup service is requested asynchronously under pressure, with a
five-minute request cooldown, in addition to its hourly schedule. No root, GitHub requests,
whole-fleet drain, or human-resume action is needed.

Cleanup and expanded-artifact metrics are prepared in activity data: managed and live-worker-held
bytes, remaining free space, observed net space recovered, cleanup errors, and latest per-worker
expanded/reused artifact counts and preparation time. `status` reads prepared data without
walking cache trees. Space held by active work or unrelated programs cannot
be reclaimed to enforce an eviction target; this is not a filesystem quota. Usage/accounting
records and credentials are never disposable cache data.

The collector also reports storage three ways, because hard-linked files still count in `du`:
named bytes (every link counted, as `du --count-links` would), bytes allocated in unique inodes,
and filesystem free space. `status` prints all three; checkout size alone proves nothing.

### Per-round private-bytes cap

A host round's private bytes are the bytes of files whose links all lie inside the round's own
writable roots: its checkout (including `.lake` and the shared-Mathlib overlay upper), the
worker's `LAKE_CACHE_DIR` and `MATHLIB_CACHE_DIR`, and a private `TMPDIR`. A file hard-linked to a
shared store is not private; a file written, unpacked or copied there is. A walk before the agent
starts records the baseline the round inherits. While the agent runs, a monitor thread measures
again every 30 seconds, and sooner when the worker scope's cgroup `io.stat` write bytes jump. Each
pass lstats every directory but rereads only directories whose mtime changed, a rotating eighth of
the rest, and files changed during the round; the pass after the agent exits is a full walk.
Rounds get no private `TMPDIR` yet, so writes under `/tmp` are not measured. Filesystem quotas are
not used: hard links fail
across XFS project IDs and bind mounts, which would make Lake copy instead of link.

| Setting | Values | Default |
| --- | --- | --- |
| `TAUCETI_ROUND_PRIVATE_BYTES`, or `mode` | `off`, `report` (measure only), `enforce` | `off` |
| `TAUCETI_ROUND_PRIVATE_CAP_GIB`, or `cap_gib` | new private GiB allowed per round | `6` |
| `TAUCETI_ROUND_PRIVATE_SCAN_SECONDS`, or `scan_seconds` | seconds between passes | `30` |

The environment overrides the per-host file `round-storage.json` in the workers state directory
(`~/.local/state/tauceti/workers/` on Linux), for example `{"mode": "enforce", "cap_gib": 6}`.
Each round reads it again, so enabling a host needs no restart. An invalid value fails the round.

In `enforce`, a round whose new private bytes exceed the cap has its agent's process group killed.
Once the group is reaped, its checkout is deleted without saving anything, through the ordinary
retention removal, which never follows links or crosses filesystems. A checkout with a mount
inside, or one that cannot be deleted, is renamed to a hidden `.<name>.abandoned-<id>` sibling for
an operator to remove. The round ends as no progress, and the PR attempt stays charged; a queue
repair task fails. While enabled, round start also checks the leased shared Mathlib entry against its
`ready.json` inventory. A mismatch stops the round before the agent starts and records a shared
Mathlib safety stop; it never deletes through the shared path. `report` logs the same findings and
keeps the round.

Each measurement is published as `round_storage` in the runtime status and as `private_storage`
in the round's `resources.jsonl` record. A finished invocation also writes
`state/<worker-id>/round-storage.json` and a `round_storage` activity event. Bubble rounds,
verification jobs and review rounds are not measured.

The plan is to enable `enforce` on a host once authoring, verification and review rounds
keep completing, deletion keeps progressing, and private copies do not regrow. Until shared
Mathlib is required and TauCeti outputs are relinked to one canonical copy, rounds that rebuild or
fetch Mathlib privately exceed the cap by design. Run `report` first to see which rounds would be
killed. The baseline walk costs a few seconds per round for a fully built checkout, and memory of
about 8 bytes per file plus a dictionary entry per hard-linked file.

## `workers add` flags

`add` takes an optional id, defaulting to the next free `workerN`, and writes an
entry with `enabled = true`.

| Flag | Sets |
| --- | --- |
| `worker_id` | `id`; omit it for the next free `workerN` |
| `--agent AGENT` | `agent` |
| `--only TASKS` | `only`, as a comma-separated list |
| `--sandbox {host,bubble}` | `sandbox` |
| `--claude-billing {subscription,api}` | `claude_billing` |
| `--budget` | `budget` |
| `--anthropic-api-key-file PATH` | `anthropic_api_key_file` |
| `--ignore-quota` | `ignore_quota`; use with an explicit subscription agent |
| `--auto-refresh` | `auto_refresh` |
| `--roadmap-only AREA` | `roadmap_only` |
| `--roadmap-skip AREAS` | `roadmap_skip`, as a comma-separated list |
| `--all-roadmaps`, `--no-all-roadmaps` | `all_roadmaps` (`true`, `false`); neither leaves it unset |
| `--roadmap-targets FILE` | `roadmap_targets`, made absolute |
| `--roadmap-targets-fallback` | `roadmap_targets_fallback` |
| `--goal NAME` | `goal` |
| `--goal-only` | `goal_only` |
| `--extra-roadmap-prompt TEXT` | `extra_roadmap_prompt` |
| `--source PATH_OR_URL` | `source`; also requires `roadmap` in `--only` and a non-empty `--roadmap-only` |
| `--author-model MODEL` | `author_model` |
| `--author-effort EFFORT` | `author_effort`; Codex, Claude, Antigravity, or Kiro only |
| `--pace CURVE` | `pace` |
| `--pace-claude CURVE`, `--pace-codex CURVE`, `--pace-agy CURVE` | `pace_claude`, `pace_codex`, `pace_agy` |
| `--stream` | `stream` |
| `--isolate-home` | `isolate_home`; useful when the id is `default` |

`add` cannot set `roadmap_extra_identities`, `respect_claims`, `reactions`,
or `restart`, and always writes `enabled = true`. Use `workers edit` for
those.

## Actions

| Action | What it does |
| --- | --- |
| _(none)_ | Same as `status` |
| `status [--json] [--watch]` | Desired and actual state. Exits nonzero if the manager is offline or a wanted worker is not alive |
| `apply [--check]` | Validate the TOML schema and manager-level rules, then reconcile. `--check` validates only |
| `add [ID] [flags]` | Append an enabled definition and reconcile |
| `enable ID` / `disable ID` | Persist desired running or stopped state |
| `restart ID [--timeout SECONDS] [--no-wait]` | Restart on the current runtime once the round in flight finishes (at once between rounds), without changing desired state; a disabled worker stays stopped. Waits for the new instance unless `--no-wait`. See [Restarts and rolling deploys](#restarts-and-rolling-deploys) |
| `remove ID` | Drop the definition and stop the worker |
| `logs ID [--follow] [--lines N]` | The durable console log. `--follow` continues across worker restarts |
| `tmux [--no-attach]` | Build the optional tmux viewing workspace |
| `manager [--interval N]` | Run the reconciler in the foreground |
| `manager-stop [--leave-workers]` | Stop the detached manager. By default it also stops its workers |
| `service ACTION` | `install`, `uninstall`, `start`, `stop`, `restart`, or `status` for the native user service |
| `edit [--editor CMD]` | Create or open `workers.toml` in an editor; it does not apply the result |
| `import LEGACY [--force]` | One-shot migration from the legacy `workers.conf` format; it does not start a manager |

`apply` without `--check`, `add`, `enable`, `disable`, `remove`, and `restart`
start a manager if none is running and return only after it accepts control
requests. `edit`, `import`, and `apply --check` do not start one.

## Restarts and rolling deploys

A round is all-or-nothing: anything it has not pushed when it is killed is
discarded. Restarts therefore happen only between rounds. `tauceti workers
restart ID` asks the worker to finish the round it is running and then exit;
the manager starts it again on whatever code is installed now. The request
reaches the loop as `SIGUSR1` from its managed wrapper. A worker that is
between rounds (sleeping after a round, backing off, or waiting for quota,
budget, GitHub or fleet capacity) exits at once instead of starting another
round. A changed definition in `workers.toml` restarts the same way.

By default the command waits as long as the round takes, then until the new
instance is running; `TAUCETI_ROUND_TIMEOUT` (6 hours) still bounds any round.
`workers status` shows `restart: after the current round` meanwhile. Two
options change this:

- `--timeout SECONDS` stops the worker if its round is still running after
  that long, discarding the round, exactly as restarts did before.
  `--timeout 0` stops it immediately.
- `--no-wait` returns once the manager has accepted the request. The restart
  still happens at the round boundary, and so does the deadline: the manager
  enforces it, not the command. Interrupting a waiting command likewise leaves
  the restart pending.

`disable`, `remove` and `manager-stop` still stop workers at once.

To deploy new worker code without losing work:

1. Update the code the manager runs: `git pull` in a source checkout, or
   install the new package or runtime.
2. Restart the manager so that it, and the runners it launches, use the new
   code. The workers keep running and are adopted:
   `tauceti workers manager-stop --leave-workers`. The native service starts
   the new manager within seconds; without it, `tauceti workers apply` starts
   one. A manager that predates graceful restarts would kill the round, so
   `workers restart` refuses to use one unless you pass `--timeout 0`.
3. Restart the workers. One at a time, each finishing its round first, keeps
   the rest of the fleet working throughout:

   ```bash
   for id in $(tauceti workers status --json | jq -r '.workers[] | select(.enabled) | .id'); do
     tauceti workers restart "$id"
   done
   ```

   Or restart them all at once, each still finishing its own round:

   ```bash
   for id in $(tauceti workers status --json | jq -r '.workers[] | select(.enabled) | .id'); do
     tauceti workers restart --no-wait "$id"
   done
   ```

A runner still executing the previous release does not understand the
graceful request; the manager then waits until that worker reports that it is
sleeping between rounds, and stops it then.

Workers of the old and new release share the host's records while a rolling
deploy runs, so a change to a shared record format can take full effect only
once every old round has ended. The Forgejo lease back-off is one: since
reviews and branch leases (fix, rebase and other branch writes) got separate
pauses, an old worker's branch lease timeout or success still writes the review
pause, so it can pause or end the new workers' reviews, and old workers' branch
work still waits out review pauses and ignores branch pauses. This is intended
and lasts only until the old rounds exit. The lease slots and each kind's probe
stay shared and intact throughout, and the slot limit holds with one exception:
an old worker admits a review probe before counting the slots, so its probe
can be one attempt over the limit when the slots are full.

## The manager, and running past logout

`workers apply` and related actions start a detached manager owned by the current
login session. To move an existing fleet to a native user service that survives
logout and comes back after a reboot, leave its workers running while the service
takes over the manager socket:

```bash
tauceti workers manager-stop --leave-workers
tauceti workers service install
tauceti workers service status
```

Omit `manager-stop` when no detached manager is running. One runtime directory
can host only one manager and one active configuration at a time. A reconcile
action that names a different `--config` file reports the conflict instead of
switching it.

That is a systemd user service on Linux and NixOS, or a LaunchAgent on macOS.
On Linux the service runs in `tauceti-workers.slice` and each worker moves itself
into its own transient scope there, as Fleet workers do. Restarting the service (to
adopt a new Worker runtime, for example) then adopts the running workers instead of
stopping their rounds. A service installed before this change keeps its workers in the
service itself: rerun `tauceti workers service install` and restart the service once,
at a quiet moment, to move to scopes.

The installer also writes `tauceti-workers.slice`. Limits set there cover the manager
and every worker scope together, so set them on the slice rather than with
`systemctl set-property` on the service, which worker scopes escape:

```bash
tauceti workers service install --cpu-quota 3200% --memory-high 48G
```

`--cpu-quota`, `--memory-high` and `--memory-max` take systemd's `CPUQuota=`,
`MemoryHigh=` and `MemoryMax=` values. A later install without an option keeps the
installed value, and an empty value (`--memory-high ''`) removes it. The install
reloads systemd, which applies new limits to running workers without a restart.

Two platform caveats:

- On Linux systems that stop the user manager after the last logout,
  `loginctl enable-linger "$USER"` keeps user services running with no login
  session.
- A macOS LaunchAgent survives terminal and SSH-session loss, but starts only
  after a graphical login. Installation says so explicitly when no GUI login
  domain is active.

At startup the worker preserves an explicit `SSL_CERT_FILE` or discovers the
host's system CA bundle, including NixOS's `/etc/ssl/certs/ca-certificates.crt`,
so quota checks keep working when uv's standalone Python defaults to a different
OpenSSL trust store. A shell-provided Nix bundle carried into the service stays
a revalidated candidate rather than a pinned trust path, so garbage collection
cannot silently disable fallback discovery.

The reconciler and the worker control sockets are portable Unix code. No Linux
`/proc` interface is required.

## Shared GitHub state by default

Workers targeting `TauCetiProject/TauCeti` use
`https://github-state.taucetiproject.org` for surveys and mirrored GitHub reads
without URL flags, token files, or per-worker configuration. The service publishes
read-only data for that public repository; GitHub writes still use the worker's
own authenticated account. Installation credentials remain on the server.

Explicit CLI and worker settings override the project configuration and default.
Use `--github-state-url ""`, `github_state_url = ""`, or project
`services.github_state.mode = "off"` to select direct reads. Without a project
manifest, `TAUCETI_GITHUB_STATE_URL=` also disables the default; project bootstrap
sets service environment bindings from the manifest. Downstream
projects retain their configured service and explicit `mode = "off"` policy;
other repositories are never implicitly sent to the Tau Ceti mirror. Custom and
private services still require their scoped client-token file. If a token file
is explicitly configured but unreadable, the client reports the configuration
failure rather than silently switching identities.

Unavailable mirror coverage or transport retains the existing direct fallback.
Fresh dispatch checks and GitHub mutations keep their existing behavior.

## Worker ids and credential isolation

Every worker id namespaces its state, checkout, review store, logs, and Bubble
home. Workers coordinate through GitHub rather than sharing local mutable state,
so several workers can use one host without sharing a checkout. A maintenance
branch claim lives in the PR head repository, where the worker that can update
the branch can also maintain its lease; roadmap and progress claims use the
canonical repository by default. Review markers, claims, and compare-and-swap
push and PR helpers keep workers from overwriting one another when they select
the same target.

Every id other than `default` also enables credential isolation. On Linux and
other non-macOS hosts, the worker gets a private `$HOME` containing private
Claude and Codex credential copies. GitHub CLI and Git configuration remain
shared so the worker still acts as the operator's `gh` account. `--isolate-home`
applies the same isolation when the id is literally `default`.

The Lean build caches are handled outside that isolation, in two different
ways, because they are written differently.

Toolchains are shared outright: `$ELAN_HOME` points at the login user's
`~/.elan`, so one install serves every worker and your own checkouts. Installing
a toolchain takes a per-toolchain lock and lands by rename, so workers racing for
the same one is safe. Left per-worker, 22 installs covered 6 distinct toolchains.

Mathlib's `.ltar` cache is *not* shared as a download target. `lake exe cache
get` takes no lock, and in any checkout older than
https://github.com/leanprover-community/mathlib4/pull/42752 it writes fixed-name
temporary files, so two workers downloading into one directory can leave a
corrupt `.ltar` under a name every later run trusts — including yours. Each
worker therefore downloads into its own `$MATHLIB_CACHE_DIR` under its state
directory, and before each round it exchanges *finished* files with the pool by
hardlink: it promotes what it fetched last round and takes a link to everything
the pool has that it lacks. A hardlink is atomic and an existing name is never
replaced, so the pool only ever gains complete artifacts, costs no extra disk,
and a worker downloads only what nobody on the machine has. Left per-worker
entirely, half of one week's 10.2 GB of `.ltar` traffic was a file another worker
already had.

`$LAKE_CACHE_DIR` stays per-worker too. It normally sits under the toolchain
directory, and would otherwise follow `$ELAN_HOME` into the pool, but unlike an
install it is written throughout every build. That keeps the default
`LAKE_ARTIFACT_CACHE` store private to the worker that fills it. Once canonical
`main` moves to a different `lean-toolchain`, the next host checkout preparation
clears this private store while no agent is
running. Switching between PR branches does not count as a bump and therefore
does not churn the cache.

Setting any of the three yourself overrides this. `scripts/share-build-caches`
folds the private copies an already-running fleet accumulated into the pool
without re-downloading them.

On macOS, `$HOME` stays unchanged because both Claude Code and GitHub CLI use the
login Keychain. `tauceti` redirects `$CLAUDE_CONFIG_DIR` and `$CODEX_HOME`, which
isolates Codex, but host workers still share the login user's Claude account.
Bubble rounds copy that shared Claude credential into a private transient
directory without modifying the Keychain. See [the sandbox notes](sandbox.md)
for that handoff.

What an isolated worker inherits is the credential, not your configuration. Its
`.claude` directory gets a `settings.json` of its own, no `CLAUDE.md`, and only
the one `pi` skill the worker itself dispatches through, so a round behaves the
same whoever ran it and your personal instructions cannot contradict the task
prompt. Edit that generated `settings.json` in place to tune a worker; it is
written once and never overwritten. `TAUCETI_INHERIT_CLAUDE_CONFIG=1` restores
the previous behaviour of sharing your own `CLAUDE.md`, settings, and skills,
including on a worker already seeded the clean way; a `settings.json` you have
edited is kept rather than replaced.

## Cleanup and uninstalling

Every round starts the cleanup collector (`tauceti cleanup --all-data-roots`) in
the background, at most once an hour per data root, at low CPU and I/O priority
and for at most 40 minutes, unless the systemd timer installed by `workers
service install` already collects that data root. The collector expires logs
and verification runs older than three days, idle checkouts, and shared build
pools, and deletes the data roots of earlier installations once no worker or
round holds their locks. Sizing the shared build pools means stating every file
in them and in every worker's build trees, so the collector does that at most
every 12 hours, or at once when free space nears its target or the pools may
have reached their cap; runs in between estimate the pools' size from that
inventory and the disk's growth since, and keep any expired pool entry whose
module outputs (its `.olean` files) a checkout still links until the next full
inventory. A busy checkout protects only the entries whose outputs it links: an
older version of a module that merely shares a byte-identical `.c` or `.ilean`
with the checkout's build is not in use and is collected. With the systemd service
installed, rounds start it at most every 20 minutes, and every 5 minutes while
disk headroom is low. It also deletes, for every worker and at every round
start, the recovery records, retained checkouts, cleanup queues, verification
checkpoints and continuation state that older releases kept: rounds are
all-or-nothing, so this legacy data is deleted, never migrated.
Every round start also records its data root in `cleanup-roots.json` in the activity
directory, and the timer's collector collects every root recorded there in the last 30 days,
whichever installation sharing that activity directory wrote the unit (on a Fleet host, the Fleet
worker manager's root and a separate `tauceti workers` manager's root); a recorded root is never
treated as an earlier installation's to delete. Rounds of a recorded root then start no fallback
collector. A fallback collector that finds another collector running waits for it, at most 55
minutes, and then collects its own root; its marker in the activity directory
(`cleanup-fallback-*.json`) records `blocked_at` while it waits and `gave_up_at` if it stops.
Its output goes to `cleanup-fallback.log` in the activity directory. Set
`TAUCETI_BACKGROUND_CLEANUP=off` to stop rounds from starting it.

To remove everything TauCetiWorker stored for your account, stop the workers and
run `tauceti purge` before uninstalling the code:

```bash
tauceti workers manager-stop
tauceti purge          # prints what would be removed
tauceti purge --yes    # removes it, and the worker service and timers
uv tool uninstall tauceti
```

`--config` also removes `workers.toml` and other settings. `~/.elan` is kept
because other Lean projects share it; `elan toolchain gc` reclaims toolchains
nothing uses.

## State on disk

| Path | Contents |
| --- | --- |
| `<state>/<id>.json` | Per-worker status, heartbeated every two seconds |
| `<state>/manager.log` | The detached manager's own console |
| `<state>/logs/<id>/work-*.log` | Durable per-run console logs |
| `<runtime>/manager.sock`, `w-<id>.sock` | Control sockets, mode 0600 |

`<state>` is `$TAUCETI_WORKERS_STATE_DIR`, else `$XDG_STATE_HOME/tauceti/workers`,
else `~/Library/Application Support/tauceti/state/workers` on macOS, else
`~/.local/state/tauceti/workers`. `<runtime>` is `$TAUCETI_RUNTIME_DIR`, else
`$XDG_RUNTIME_DIR/tauceti`, else `/tmp/tauceti-$(id -u)`; it must be owned by you
and inaccessible to other users, or the manager refuses to start.

Each managed worker publishes a structured state such as `waiting-quota`,
`surveying`, `running`, or `backoff`, along with its current phase and target and
the path to its logfile. That is what `tauceti workers status` and the
dashboard's workers view read.

Work rounds read kernel resource counters at start and finish, with live refreshes once a
minute. Telemetry never scans the host process table. Live statistics appear under
`resources` in `workers status --json`; completed rounds append structured records to
`logs/<worker-id>/resources.jsonl`. Cumulative completed-round statistics live in
`state/<worker-id>/resources.json` and survive restarts.

Completed-round CPU includes the round and its reaped descendants, using `getrusage()`.
A live value excludes unreaped children and has `cpu_complete=false`. Average CPU uses
elapsed wall time: 100% means one logical core. The worker average includes time between
rounds since recording began; the round average covers just that round.
`max_process_rss_bytes` is the kernel's single-process high-water reading, including
reaped children. New records do not report sampled process-tree RSS.

`resources.worker_scope` separately reports cumulative CPU, anonymous/file/kernel/charged
memory, scope-lifetime peak charged memory, task count (including threads), and optional
per-device I/O and stall counters. This scope includes the wrapper, loop, coding rounds,
and independent background verification. Its CPU must not be added to round CPU totals.
Charged memory and its peak include cache and kernel memory; they are not RSS, PSS, or an
exclusive share of shared Mathlib files. Missing counters remain unavailable, and workers
without a dedicated Linux scope retain round CPU accounting without scope measurements.
All cgroup access is read-only; unavailable telemetry does not delay work.

Reporting does not control whether useful work may continue. Status lock waits
are bounded and unsent fields retry on a later update; a failed status write leaves the supervisor's identity available
over its control socket and retries the pending fields on a later heartbeat.
Unavailable log files fall back to console output. Optional GitHub identity caches,
CLI instrumentation and endpoint metrics may also fail without rejecting an
authenticated request. A temporary CLI launcher preserves quota handling when
the normal launcher directory is unavailable, without moving retained publications.
Under these failures, retained metrics can be incomplete and worker status marks
degraded instrumentation.

A final cost-receipt write failure preserves the native agent's exit status and
result. The accounting bridge still attempts settlement, while missing receipts
retain their spending reservations until recovery. Actual funding admission and
provider quota handling continue to apply independently of reporting.

## tmux is a viewer, not the supervisor

`tauceti workers tmux` opens one dashboard window plus one log-following window
per enabled worker. Killing that session does not stop any worker, and running
the command again rebuilds the view from the configuration and the durable logs.
tmux is optional; workers run without it.

## Migrating from `workers.conf`

`workers.conf` is a legacy line-oriented format: one `tauceti work --loop`
command per line, each with an explicit `--worker-id`. It is only ever read by
the one-shot import, which refuses to overwrite an existing `workers.toml`
without `--force`:

```bash
tauceti workers import workers.conf
```

Anything the legacy parser does not recognize is an error naming the file, line,
and token, so a partial migration is never silently accepted.

## Integration-only dependency repairs

Bors retries an unchanged automatically reviewed bump after main advances, with
three retries per head. This uses the existing Bors heartbeat and leaves the
branch and its reviews intact. Workers do not request queue retries.

Bors durably hands a confirmed singleton failure to proof repair when no retry
is currently possible or its budget is exhausted, then publishes
`bump-integration`. Later main advances cannot retry that handed-off head.
The bump phase recognizes that status alongside a green standalone build. Before
spending on an editor, it checks the live exact-head PR and Bors `bump_repairs`
handoff. Pending or active queue work, withdrawals, draft/closed PRs and holds
are excluded. A second check after taking the normal branch claim closes the
selection gap. Failed observations decline the candidate and leave unrelated
work available. Automatic dependency bumps continue under the existing loop backoff and quota limits. The repair session fetches
and merges current main, diagnoses the actual integration failure, preserves
the dependency target and verifies its changes before pushing. Healthy surveys
make no additional API calls.

Claim collisions skip to other candidates without consuming a repair attempt. Only consecutive all-busy passes
use a small capped retry pause; they never enter the general failed-round backoff.
