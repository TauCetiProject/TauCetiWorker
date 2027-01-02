# `tauceti work` reference

`tauceti work` does one round and exits; `--loop` runs the driver. The same flag
list is in `tauceti work -h`. For persistent workers, see
[the workers documentation](workers.md).

## Flags

| Flag | What it does |
| --- | --- |
| `--loop` | Run the driver: keep doing rounds, pacing against quota between them, instead of one. |
| `--only TASKS` | Restrict the round to a comma list of `rebase,bump,progress,fix-ci,fix,review,roadmap,lint-repair` (default: the whole cascade). |
| `--skip TASKS` | Drop a comma list of tasks from the cascade. Combines with `--only` by subtraction. |
| `--pr N[,N...]` | Work only on these pull requests (comma list or repeated flag; a leading `#` is accepted). A filter over what the round would already have done: it can never make a PR actionable that the survey passed over, and never bypasses branch claims, attempt budgets or a peer's in-progress review. Intersects with `--only`; `progress` and `roadmap` name no existing PR, so a targeted round drops them rather than falling through to unrelated work, and it makes no GitHub writes about PRs you did not name. When none of the named PRs are actionable the round reports why for each one and exits without progress. An empty or unreadable value (`--pr ""`, `--pr ,,`) is an error rather than silently no targeting. |
| `--agent AGENT` | `auto` (default), `codex`, `claude`, `agy`, `kiro`, `grok`, `deepseek`, `minimax`, or `pi`. `agy` is explicit-only and subscription-paced; Kiro, Grok (host-mode authoring only), OpenRouter providers, and Pi are explicit-only and unpaced. |
| `--provider PROVIDER` | Pi inference provider. Applies only to `--agent pi`, which requires it via this flag or `TAUCETI_AUTHORING_PI_PROVIDER`. |
| `--author-model MODEL` | Exact authoring model for an explicit provider (CLI > provider environment > committed default). |
| `--author-effort EFFORT` | Authoring reasoning effort for an explicit Codex, Claude, Kiro, Grok, or Pi provider. |
| `--account EMAIL_OR_ID` | Require the Codex credential to be this account (email, or the workspace UUID `tauceti doctor` prints) and refuse to run otherwise. Checks only; never switches. Needs an explicit `--agent codex`. |
| `--github-account LOGIN` | Select the GitHub login for this process and its children; verifies the credential before work and leaves gh's active account unchanged. Also accepted by the dashboard, `status`, and `doctor`. |
| `--bubble` | Run code and review agents inside the Bubble sandbox instead of directly on the host. The outer survey and coordination, plus all progress-report rounds, remain on the host. |
| `--host` | Deprecated no-op: the host is now the default. It only warns; pass `--bubble` for the sandbox. |
| `--stream` | Stream the agent's log to the terminal instead of a file under `logs/`. |
| `--roadmap-only AREA` | The single roadmap area for roadmap rounds (empty = the agent chooses among the eligible areas), or an [umbrella](umbrellas.md): a set of areas named by `umbrellas/NAME.toml` in the roadmap repository. An umbrella round authors in one member area drawn by weight and maintains pull requests in every member; an area of the same name wins. A name that is neither is refused at startup, with the closest names suggested. |
| `--roadmap-skip AREA[,AREA...]` | Roadmap areas to exclude from selection (`--roadmap-only` wins on overlap; an umbrella loses the skipped members). An entry that names no area draws a warning at startup. |
| `--all-roadmaps` | Let rounds that choose their own area (no `--roadmap-only`, or an empty one) choose among every roadmap. Without it they choose among the core roadmaps, those whose `metadata.toml` sets `core = true`, or among every roadmap when the repository marks none. A pinned area, umbrella, target list or fleet focus is used as given either way. `--no-all-roadmaps` overrides `TAUCETI_ALL_ROADMAPS=1`. |
| `--roadmap-targets FILE` | Author only from an operator [target list](target-lists.md): each roadmap round takes one open item whose prerequisites have landed, claims it, and assigns it to the agent; with nothing eligible the round authors nothing. `--roadmap-only` and `--roadmap-skip` narrow the areas it draws from (an umbrella to its members that are roadmap areas now). Re-read every round; an empty value means no list. |
| `--roadmap-targets-fallback` | With `--roadmap-targets`: a round the list offers nothing [authors open work](target-lists.md#open-work-when-the-list-offers-nothing), as a worker without a list would, under `--max-open-prs`. An unreadable list or pull request listing still authors nothing. |
| `--goal NAME` | Author from the [goal](target-lists.md#goals) `goals/NAME-items.md` of the roadmap repository, read each round from that round's roadmap checkout and taken like `--roadmap-targets`. With no eligible item the round authors as under `--roadmap-only` in one of the goal's areas outside `--roadmap-skip`. A missing or unmarked file stops the round. Exclusive with `--roadmap-targets`. |
| `--goal-only` | With `--goal`, a round with no eligible item authors nothing. |
| `--extra-roadmap-prompt TEXT` | Operator guidance rendered into the roadmap prompt as its own section, steering the choice of target within the designated roadmap (and of area under `--roadmap-only ""`; an unpinned worker still draws its area at random first). It cannot override `--roadmap-skip`, others' claims, or the repository's rules; other phases ignore it. At most 4096 characters, not blank. |
| `--source PATH_OR_URL` | Supplementary local Git repository directory or Git repository URL (checked-out/default `HEAD`) for authoring a PR. A shallow snapshot is stored in worker state, refreshed on later rounds, and mounted read-only in Bubble mode. Requires the roadmap phase to be enabled and one specific `--roadmap-only AREA` (an umbrella is refused); other enabled phases ignore it, and the roadmap and review quality remain authoritative. |
| `--roadmap-extra-identities LOGIN[,LOGIN...]` | Extra GitHub logins, beyond your `gh auth` identity, whose claimed intentions the worker treats as its own (won't avoid). |
| `--ignore-claims` | Don't avoid targets others have claimed on the intentions board (claim-respect is on by default). |
| `--own-branches REGEX` | Maintain only pull requests whose head branch name the regular expression matches anywhere: `rebase`, `fix`, `fix-ci`, `bump`, and `lint-repair` take no other, and only your matching ones count toward `--max-open-prs`. Reviews are unaffected, but the worker closes a PR automatically (at the fix-round, repair-attempt, or review-error cap) only on a matching branch. See [roadmap backpressure](#roadmap-backpressure). |
| `--progress-strategy threshold` | How progress rounds find a report to write. Unset, the pinned TauCetiProgress's project-wide `due` check and default plan apply. `threshold` plans per roadmap on a timer of the worker's own. See [progress report strategy](#progress-report-strategy). |
| `--progress-max-open N` | Under `--progress-strategy threshold`, plan no new report while `N` progress reports of this account are open in the roadmap repository or being written (default 2). |
| `--progress-skip AREA[,AREA...]` | Roadmap areas progress rounds never report on, under either strategy. |
| `--no-reactions` | Keep the claim on an author contest off GitHub. A reviewer marks the contesting reply with a 👀 while it re-reviews, so that no second worker starts the same re-review, and also records the claim in a file under `TAUCETI_GITHUB_SHARED_DIR`, which every worker sharing that directory honours whatever its own setting. With this flag the file is the whole claim: workers elsewhere do not see it and may review the contest a second time. Reactions left by other workers are still read and honoured. A 👀 this worker queued for retry before the flag was set is dropped rather than sent. On a Forgejo source the flag changes nothing: no reaction is posted and no local claim is written there, because the source's Git leases keep a second worker off the same review. |
| `--not-full-quality` | Have agents run only the quality-pass checks Q1, Q2 and Q5 of the PR template (the duplicate and proof-length checks) and begin each other line `declined — not run`. By default they run all five. `--no-full-quality` is the same; `--full-quality`, the default, is still accepted and overrides `TAUCETI_FULL_QUALITY=0`. The last of these flags given wins. |
| `--auto-refresh` | Renew this worker's Claude access token when it expires, instead of reporting Claude unavailable until a human runs `claude` again. Off by default, and only safe when nothing else uses the same credential file — the refresh token is single-use, so the rotation logs out an interactive `claude`, a second refresher, or a copy of the credential elsewhere. Codex has its own opt-in, `TAUCETI_CODEX_AUTO_REFRESH`. See [quota and pacing](quota.md). |
| `--ignore-quota` | Ignore soft pacing for an explicit `--agent codex\|claude\|agy`; unreadable usage and provider hard limits still stop the round. Kiro, Grok, OpenRouter agents and Pi do not use the subscription pacer. |
| `--quota-cmd CMD` | External pacer, run as `<cmd> <agent>`: first stdout token = model to run, empty output or nonzero exit = wait. |
| `--pace T:B[,T:B...]` | Pacing curve as `time%:budget%` points (e.g. `0:10,50:70,90:90`): usage must remain below the interpolated budget; time 0/100 default to 0/100. Default is `60:40`; `0:0,100:100` gives the plain `used% < elapsed%` rule. |
| `--pace-claude T:B[,T:B...]`, `--pace-codex T:B[,T:B...]`, `--pace-agy T:B[,T:B...]` | Pacing curve for that provider's session and weekly windows only, in the form `--pace` takes. A provider without one follows `--pace`. A provider's own curve, from its flag or its variable, applies whatever `--pace` says; an empty value returns the provider to `--pace`. |
| `--worker-id ID` | Run an independent worker under this name; any id but `default` also isolates its credential directories (`$HOME` on Linux; provider-specific Claude, Codex, and Kiro directories on macOS). |
| `--isolate-home` | Force that per-worker isolation even for the `default` id (a distinct id already implies it). |
| `--dry-run` | Survey and print the picker's decision; act on nothing. |
| `--clear-halt` | Print and remove this worker's `halt.json`, then exit. Needs `--worker-id` or `TAUCETI_WORKER_ID`. See [identity halt](workers.md#identity-halt). |

## Roadmap backpressure

The open-PR backpressure limit follows the roadmap scope you select. A pinned
area counts only your open PRs identified for that area; an umbrella counts
those of its member areas outside `--roadmap-skip` together; an all-areas or
automatic run counts roadmap PRs in every non-skipped area. Drafts, non-roadmap
PRs, and PRs for roadmaps outside the selected scope do not consume its authoring
limit. An open roadmap PR whose area is temporarily unknown counts conservatively
in every scope until its area label resolves.

The limit is the account's across every forge the project uses, whichever forges
the worker itself surveys. A Forgejo-only worker adds the account's open
non-draft roadmap PRs on GitHub (the shared GitHub state's author counts, or the
open-PR listing), and a GitHub-only worker with a Forgejo credential adds the
account's Forgejo PRs (the host's shared Forgejo listing). That other-forge count
covers every non-skipped area, so a focused round is at least as strict as its
own scope. When the other forge's count is unavailable, authoring waits: an
unknown count never reads as zero. A worker without a Forgejo credential has no
Forgejo account to count and counts GitHub alone.

`--own-branches` narrows the same count, and the maintenance phases, by head
branch name. It is for one GitHub account that several operators run workers
under: roadmap branches end in `-<worker id>`, so `--own-branches='-(alpha|beta)$'`
keeps the workers `alpha` and `beta` to the pull requests those two opened and
leaves the account's other pull requests, and bot pull requests such as
`bump-mathlib/...`, to whoever else tends them. Add an alternative such as
`^bump-mathlib/` to keep tending those. The other forge's count is narrowed too:
on GitHub it then comes from the open-PR listing, since the shared author counts
carry no branch names, and falls back to the account's whole total if that
listing fails.

## The claim namespace

Mathlib overlap phases require the canonical shared namespace and never use its
private-fork fallback. See [Mathlib overlaps](mathlib-overlaps.md). Initialize with
`tauceti overlap init --mathlib-commit SHA`; select `overlap-scan` or `overlap-fix`
with `--only`. `--overlap-batch-commits N` / `TAUCETI_OVERLAP_BATCH_COMMITS`
controls commits per investigation session.

Two workers must not spend two subscriptions writing the same report or fixing
the same PR. They avoid it by taking a lease before they start: a custom git ref
`refs/tauceti-claims/<key>` in some repository both of them can push to, acquired
with an atomic compare-and-swap (see `scripts/claim.sh`). Which repository that
is decides how far de-duplication reaches, and the worker picks it like this:

1. `$CLAIM_REPO`, verbatim, if you set it.
2. `TauCetiProject/tauceti-claims`, the shared namespace, if your account can
   push there. Then you de-duplicate against every other operator.
3. Otherwise your own fork, which you can always push to. Then you de-duplicate
   across your own workers, and only those.

Push access to the shared namespace is granted automatically once you have had a
pull request merged into TauCeti, and the worker accepts the invitation itself
(that repository, and no other). Until then your fleet coordinates in your fork,
so nothing waits on anybody. The shared repository holds nothing but leases: no
code, no Actions, and no relationship to write access on the canonical repo,
which no worker ever needs.

If you run several workers on one host or in several containers, they get the
same answer and coordinate with no configuration. Set `CLAIM_REPO` when you want
to pin a namespace of your own anyway, for instance to keep two fleets under
different `gh` accounts from contending with each other. Free-choice roadmap
agents on the GitHub host path receive that resolved namespace for their own
`author/<area>/<slug>` claims; a failed namespace lookup falls back to the
already selected authoring fork. Nothing renews such a claim, so the prompt has
the agent ask for a lease as long as a round's limit (`TAUCETI_ROUND_TIMEOUT`),
or as long as `CLAIM_TTL` when that is longer, and release it when it gives the
target up. With a target list, the worker takes its claim before launching the
agent instead, and renews it. Native sources retain their own claim wrapper and
source identity.

Claims are cooperative. Honouring one only avoids duplicate work; the guarantee
that two workers cannot clobber each other's branch is the `--force-with-lease`
CAS in `git-safe-push`, which does not depend on claims at all. But the work a
claim guards (an agent repairing or authoring a PR, a review, a progress report)
is paid for, so a claim that cannot be acquired (a namespace this account cannot
push to, GitHub unreachable or refusing this host) defers that work rather than
running it unclaimed: branch, authoring and review claims wait about a minute
and select again, and a progress round is skipped. `claim.sh` reports a claim
namespace it cannot read as an error (exit 2), never as an absent claim.

The wait is bounded, because duplicate paid work is a smaller risk than a fleet
that stops: once a worker's claim namespace has been unreachable for
`TAUCETI_CLAIM_UNREACHABLE_WAIT_S` seconds (default 600; 0 never waits), branch,
authoring and review work proceeds unclaimed with a red warning in the log and a
`claim_unclaimed` activity receipt. The outage is dated from its first failed
acquire, recorded in the worker's `claim-outage.json` state file so that round
exits, retries and other candidates do not restart the wait; only a successful
acquire ends it (a collision shows the namespace readable, not writable), and a
record with no failure in the last 30 minutes is forgotten. Progress rounds keep skipping, which stops no other work.

Credits for goal sections live in the same shared repository, under
`refs/tauceti-credits/v1/`, which lease clean-up leaves alone; a worker that
leases in its fork reads them but cannot write one. See [credits](credits.md).

## Claims on the intentions board

These are a different mechanism from the leases above: a coarse, human-visible
statement of intent rather than a per-task lock.


Within an area, roadmap workers respect finer-grained claims registered by other
contributors on the [intentions board](https://github.com/leanprover-community/intentions):
an open issue in the roadmap repo labelled `intention` that someone has claimed
is treated as theirs, and the worker is told not to author it. An intention
belongs to an area when it carries the `roadmap/<area>` label or names the area,
or one of its sub-roadmaps, in its form's "Roadmap area" answer (in its title or
body when that answer is missing). "You" is your own `gh auth` identity. If you
run workers under several
accounts, or coordinate with someone whose intentions you are fulfilling, list
those logins with `--roadmap-extra-identities` so the worker does not avoid your
own side's claims. This is cooperative and fail-open;
`--ignore-claims` or `TAUCETI_RESPECT_CLAIMS=false` opts out.

An assigned intention with the maintainer-applied `administrative-hold` label is different: every
worker avoids its scope, even when authenticated as the assignee and even with `--ignore-claims`.
Reading these holds is fail-closed, so a GitHub error stops roadmap authoring. The hold remains tied
to the normal intentions lifecycle: when its dated claim expires, the bot clears the assignee and
the hold becomes inactive. Workers read the board from GitHub and share each read on their host
for 10 minutes, so a new hold or claim reaches a host's rounds within 10 minutes; a round that
already started keeps the list it began with.

## Codex model selection

The committed Codex authoring profile defaults to `gpt-6.2-sol`. Before the real
authoring task, the worker makes a tiny read-only Sol access probe and caches the
result for one hour for that worker and ChatGPT account. It steps down the
fallback chain (`gpt-6.1-sol`, then `gpt-6-luna`) only after two consecutive
rejections that identify a model-access problem for each skipped model. A
rejection is either a structured 400, 403, or 404 error, or one of the exact
messages that Codex 0.165.0 and later print without a status: the model is not
supported with a ChatGPT account, needs a newer Codex, or does not exist. Rate
limits, server errors, context errors, malformed output, and ordinary failures
pause the round without downgrading. All probes are read-only, and the real
authoring prompt is always executed exactly once.

An explicit `--author-model`, `TAUCETI_AUTHORING_CODEX_MODEL`, or legacy
`TAUCETI_CODEX_MODEL` is a pin: it bypasses both the probe and the fallback.

A generic authoring override is rejected with `--agent auto`, because the model
or effort may not apply to whichever provider quota selection picks.

## Kiro exact-model selection

Kiro is explicit-only. The committed authoring default is `gpt-5.6-sol` at high
effort; `--author-model claude-opus-5` selects Kiro's current exact Opus ID.
Before either a host or Bubble launch, TauCeti runs
`kiro-cli chat --list-models --format json` and requires the requested exact ID
to be present. That command sends no prompt. A missing entitlement pauses the
round instead of invoking Kiro Auto or silently downgrading.

Reviews use the independent `TAUCETI_REVIEW_KIRO_MODEL` pin, defaulting to the
same exact Sol ID. Use `KIRO_API_KEY` for headless authentication or
`kiro-cli login` for a persisted browser login.

## Generic Pi authoring

Select Pi explicitly with `--agent pi` or `TAUCETI_AGENT=pi`. This selection is
available in `work` and `work --loop`. Automatic selection, the TUI and managed
worker configurations use their existing agent sets.

The provider and model are required. Pi supports fuzzy model matching, so use
the exact IDs from your Pi configuration. Each CLI option takes precedence
over its matching environment variable. Thinking levels are `off`, `minimal`,
`low`, `medium`, `high`, `xhigh` and `max`. The Worker defaults to `high` and
passes the level to Pi, which applies the model's limits.

Give a nonempty `--only` with at least one task left after `--skip`. Pi supports
`roadmap`, `fix`, `fix-ci`, `rebase`, `bump` and `lint-repair`. Pi rejects
`review`, `progress`, `overlap-scan`, `overlap-fix` and `security-audit` in the
effective task list. Pi runs on the host with existing host permissions and
rejects `--bubble`.

Before starting the Worker, export an absolute `PI_CODING_AGENT_DIR` such as
`"$HOME/.pi/agent"` to reuse existing Pi settings and credentials. When the
Worker moves `HOME` and the variable is unset, Pi uses configuration in that
isolated home. The Worker leaves Pi credential setup to the operator. For the
shell installer, it carries the original home's managed Node.js directory
into Pi's PATH. If your installer needs an explicit PATH entry, run
`export PATH="$HOME/.local/share/pi-node/current/bin:$PATH"` before starting
the Worker.

The Worker sends every prompt to Pi on stdin for compatibility with older releases.
If the final answer reaches the output token limit, the round fails. Pi can still
continue after a truncated tool call and finish successfully.

Use `--stream` to follow Pi's text, tool results, and retry status live. The
same readable transcript goes to the round log by default. Completed
assistant messages show visible thinking in full up to 200 Unicode characters.
Longer thinking shows the first and last 90 characters with an ellipsis.
Reported token usage comes from completed assistant responses. Generic Pi has no subscription
quota pacing or monetary cost accounting. GitHub pacing still applies.

## Credit usage

`tauceti usage [--provider kiro|openrouter] [--json]` is a prompt-free,
read-only telemetry command. `--provider` is repeatable and defaults to both.
`--kiro-burn-rate CREDITS` and `--openrouter-burn-rate USD` add estimated rounds
remaining to the report; they do not pace or select a provider. The equivalent
environment defaults are `TAUCETI_KIRO_BURN_RATE` and
`TAUCETI_OPENROUTER_BURN_RATE`.

Kiro usage comes from the CLI's ACP extension and retains fractional credit
values. OpenRouter's inference key reports key usage/limits; an optional
`OPENROUTER_MANAGEMENT_KEY` adds account-wide purchased-credit telemetry.

## GitHub accounts

Use `--github-account LOGIN` or `TAUCETI_GITHUB_ACCOUNT` to bind a worker to one
GitHub account. With neither set, existing `gh` authentication behavior is
unchanged. Selection occurs before per-worker HOME isolation. TauCeti reads
`gh auth token --hostname github.com --user LOGIN` with inherited token overrides
removed, then verifies the resulting credential against GitHub's `/user` API.
When no named credential is stored, an inherited `GH_TOKEN` or `GITHUB_TOKEN`
may be used, with the same identity check. Missing, rejected, or mismatched
credentials stop the command; TauCeti never switches to another account.
`work` repeats the check at the start of every round, and a mismatched login
or a suspended account stops the worker until
`tauceti work --worker-id ID --clear-halt` (`tauceti workers clear-halt ID`
for a managed worker), while an HTTP 401 makes it wait and recheck with
backoff until the credential is fixed; see
[identity halt](workers.md#identity-halt). A worker with `--forgejo` and
`TAUCETI_FORGEJO_USER_ID` is checked the same way on its Forgejo
source.

The selected token lives in the worker's environment and is inherited by loop
rounds, review tools, host agents, and Git's `gh auth git-credential` helper.
Tokens are absent from command arguments, logs, and `workers.toml`. Git helper
selection and author/committer name and noreply email are process-local;
your global Git configuration is unchanged. Signing remains configured as before;
ensure your signing key covers the selected account's noreply email if you require
verified signed commits. GitHub SSH URLs are routed through
HTTPS. SSH Git transport is disabled in the selected worker, so conflicting
operator URL rewrites fail closed instead of choosing an unrelated SSH key.

Each worker tends its selected account's PRs and resolves that account's fork.
`TAUCETI_FORK` and `CLAIM_REPO` remain explicit overrides. Workers using different
forks coordinate only if all accounts can write the same claim repository.
`--roadmap-extra-identities` affects intentions ownership, not authentication
or PR maintenance. The GitHub login is independent of the agent's subscription
account selected or checked through provider credentials and `--account`.

The dashboard displays the selected login and includes it in copied launch
commands and persistent worker definitions. Choose it when opening the dashboard,
for example `tauceti --github-account alice`. In `workers.toml`, set
`github_account = "alice"` per worker; changing it changes the worker definition
fingerprint and causes the manager to restart the worker. The shared manager
removes dashboard account selection before spawning workers; a worker with no
`github_account` uses the original host credentials. This also applies when the
manager is started from a shell with `TAUCETI_GITHUB_ACCOUNT` set.

Bubble mode requires `--github-account` support in Bubble's `open` command and
the `github-account` capability in its running proxy. The companion implementation
binds each scoped container token to its selected credential in the host's private
proxy registry. The real GitHub token stays on the host. Old installations fail
before an agent starts. After credential rotation or revocation, restart the
worker to obtain a replacement; a running worker never falls back to the active
`gh` account.

## Cost model

`tauceti cost-model` is a read-only analysis of the agent logs and provider
transcripts already under `logs/` and `state/`. It reports distributions of
Lean/cache tool time by provider and phase, and exploratory author-orientation
times from session start to the target claim and first edit. `--json` emits the
same measurements for notebooks or dashboards; `--limit N` samples the newest
sessions (`0`, the default, means all available sessions). A limited sample cannot
measure revision sessions per reviewed PR, so it reports phase distributions but
omits the combined LOC headline unless `--ai-usd-per-changed-loc` is supplied.

The AI section is measured from token counters rather than supplied as a dollar
constant. Claude rows are de-duplicated by message id (one assistant message is
normally repeated once per content block), and delegated Claude sessions are
charged to their parent. Codex is priced request-by-request so its long-context
tier is applied to the requests that actually cross the threshold. Prompt-cache
reads and Claude's 5-minute/1-hour cache writes use their distinct displayed
rates. Those rates come from `tauceti_worker/prices.json`, a byte-identical copy of
the review engine's own dated table (TauCetiProject/TauCetiReview `runner/prices.json`):
rates are edited there and re-vendored here, CI fails when the copy drifts, and the
report stamps the copy's digest as `pricing.prices_sha` so a figure stays traceable to
the rates behind it. The default review source is the local canonical TauCetiData checkout at
`~/.cache/tauceti-review/data/TauCetiData`; use `--review-data-dir` to point at a
different checkout. Production review records are de-duplicated by their durable
key, with shadow experiments excluded.

The text report separates preparation and revision costs by exact model ID,
including session counts and pricing coverage. It gives the observed mix and
per-model cost scenarios. Each combines
preparation-attempt cost amortized over observed opened PRs, the review archive's
observed rubric runs per PR, and measured revision sessions per reviewed PR.
The per-model scenarios use the shared observed review and revision rates;
they are accounting comparisons, not measured model performance. `--ai-family`
chooses which observed or family scenario feeds the LOC model.
`--ai-usd-per-changed-loc` remains available only as an explicit override; it has
no default. Token counts are measurements, while dollar figures are
API-equivalent conversions of subscription activity at the dated rates printed
in JSON. Model choice is not randomized, so differences between the Sol and Opus
samples are descriptive rather than causal.

The CI and R2 model uses the current repository size, defaulting to 2.7 million
LOC. The baseline follows `--current-repo-loc`; an explicit
`--reference-repo-loc` selects a different baseline for a growth scenario.
The CI headline and component breakdown show the estimate at the current size.

The CI and R2 sections are a model, not billing telemetry. Their measured
defaults are dated snapshots and every important assumption is an overridable
flag: builds per PR, runner minutes and comparison prices, cache object count,
compressed transfer size, and retained storage. Run `tauceti cost-model -h` for
the full list. In particular, the displayed runner price is a public GitHub
runner equivalent, not a claim about a private Namespace contract, and R2
request costs are gross marginal costs before the account-wide monthly free
tier.

The LOC section combines those infrastructure estimates with the measured
API-equivalent preparation/review/revision scenario. It reports changed LOC and
net retained LOC separately, using the observed churn ratio, and prints both the
marginal changed-LOC model `C(N)` and the churn-adjusted retained-growth model
`T_retained(N)` in dollars and scientific notation. The cumulative table labels
the unadjusted integral as a no-churn baseline rather than treating changed LOC
as repository size. By default it projects to `1e6`, `1e7`, and `1e8` retained
LOC; repeat `--projection-loc N` to choose other targets.

The scaling coefficient is explicitly a scenario rather than a forecast. The
default decomposition uses a 2026-09-18 sample of 40 PR jobs and 20 post-merge
jobs to classify runner time as fixed/setup, touched-code, or repository-wide.
In a separate 97-run cross-check, total PR-build wall time had Pearson
correlations of only `0.06` with changed LOC and `0.04` with changed-file count,
so the touched-code bucket is an accounting proxy rather than a fitted
touched-files slope.
Only the repository-wide component and complete-cache R2 reads grow with `N`;
the other components stay constant per changed LOC. The six decomposition
values are relative weights (the preferred flags end in `-weight`; the
`-minutes` spellings remain aliases), while `--changed-loc-per-pr`,
`--changed-per-net-loc`, `--reference-repo-loc`, `--current-repo-loc`, and
`--ai-family` expose the conversion assumptions. JSON output also
contains a pessimistic comparison in which all current infrastructure cost
scales with repository size. Operational improvements and changing PR shape can
dominate repository growth, so long-range totals, especially `1e8`, should not be
read as predictions.

## GitHub request accounting and shared reads

Tau Ceti workers use the public GitHub state mirror by default, without a URL or
client token. Complete surveys and mirrored histories come from that service;
unavailable coverage retains direct fallback. `--github-state-url` overrides the
service, and an empty URL explicitly selects direct reads. Custom and private
services use `--github-state-token-file`; downstream project policies take precedence.

Workers account for actual `gh` HTTP requests, including pagination and retries, in
`state/github-shared/requests.jsonl`. Records contain worker, phase, endpoint, method, status,
and rate-limit headers; tokens, query parameters, bodies and raw debug traces are excluded.
Inspect the retained trailing hour with:

```sh
python3 tauceti_worker/github_transport.py --hours 1
```

Counts measure requests, not GraphQL point charges. Host engine and agent calls are instrumented
through an inherited `gh` wrapper. Commands bypassing that PATH, direct HTTP clients, and Bubble's
separate proxy are outside this accounting. The current science fleet runs on the host.
The log rotates at 64 MiB and retains one previous file.

When the state service fails (any reason except a coverage gap), the host records a two-minute
fallback window in `state/github-shared/fallback.json`. A read-only `gh` command that replaces a
service read which just failed, started in that window, including any quota waits it then makes,
draws from a host-wide token bucket per
account and quota bucket under `state/github-shared/fallback-pacing/`. It allows a burst of 20
requests, then refills at `TAUCETI_GH_FALLBACK_SHARE` of the account's remaining quota, less 200
kept for writes, spread over the time left before the reset. Concurrent readers reserve successive
refills instead of racing for one token; requests and GraphQL points beyond one per command,
such as pagination, are debited after the command. While the remaining quota is within the 200
kept back, readers wait for the reset without reserving. A caller that would fail fast on quota
waits at most 60 seconds (never past `TAUCETI_GH_PROXY_WAIT`), optional reads not at all, then
fails with `gh: fallback read pacing (...); Retry-After: N`, N at most 61 seconds. That is a local
wait, never GitHub's hourly limit: `gh_run` retries the read in place a few times, and a stage that
still gives up pauses for N seconds without charging the PR. Quota and cooldowns are checked again
after each pacing wait. Writes, quota probes, reads served by the service, and reads that never
asked it (fresh and direct checks, the review engine's and agents' own `gh` calls) are not paced.

The worker also shares answers about its credential across the host for an hour: the review
engine's plain `gh api user` (for a pinned, verified credential) and the OAuth scope check
(`gh api --include user`). A reissued token is a new credential and asks again.

A command is not sent while a quota bucket it spends is known to be exhausted. Commands other than
`gh api` are classified in advance: `gh pr`, `gh issue` and `gh repo` spend GraphQL, `gh pr diff`
also REST core, and `gh repo sync`, `gh repo fork` and the rest REST core only. Waits for an
hourly reset, in the `gh` wrapper, the loop and stage pauses, add a random delay of up to
`TAUCETI_GH_RESET_JITTER` seconds so the fleet does not wake together.

Complete open-PR inventories share a 15-second cache; comment histories and permission reads
share a 30-second cache. Keys include credential fingerprints and PR revision hints. Per-key
file locks coalesce concurrent misses. Failed or incomplete histories never enter the cache.
Writes invalidate cached reads. Dispatch checks, progress checks, engine ownership/claim checks,
and reaction leases remain live. Child rounds reuse verified identity for up to an hour under
the same credential; fresh named selection still verifies the token.

Issue comments, inline thread histories and reaction reads use paginated GraphQL, preserving
REST comment IDs, bot logins and reply links. Host review-engine complete-history REST commands are
translated for its known projections (`.[]`, `.[] | @json`, and the scoreboard ownership filter, with local `jq`);
unsupported forms pass through unchanged. Cold reaction callers carrying only a REST numeric
ID may need one REST lookup for its immutable GraphQL node ID. Publishing writes remain REST.

Observed response headers override optimistic `/rate_limit` readings. A live zero reading also
blocks optimistic responses with contradictory reset windows until the observed exhaustion resets.
GraphQL logical failures with HTTP 200 are attributed to quota too, and failure attribution survives
a reset that occurs while an engine is exiting. An exhausted bucket
blocks further requests until reset while allowing direct reads from the other bucket. Secondary
cooldowns are shared too. Loop startup waits during exhausted identity verification. Host child
calls wait at most 900 seconds; longer waits return a quota error so the loop can pause before
another paid round. Ambiguous writes are never automatically replayed. GitHub exhaustion during
checkout, review, repair, or progress publishing is a machine-wide pause and does not consume
that stage's PR attempt allowance. Already settled provider costs remain settled costs.

Selective surveys should retain the complete lightweight inventory, inspect changed heads or
`updatedAt` values first, and reconcile unchanged PRs on a bounded rotation. Recheck expiring
claims independently of GitHub's update clock, and always revalidate the selected candidate live.
Keep scanning merge-ready PRs for new contests. Validate a selective picker against the existing
picker in shadow mode before changing selection; track missed candidates, time to selection,
oldest uninspected PR and requests per productive round. This bounds discovery delays without
turning a missing/deleted comment or a stale cache into permission to spend.

## Shared attempt budgets

Each worker counts its repair attempts in its own state directory.
`TAUCETI_SHARED_ATTEMPTS_DIR` names a directory that holds those counts for every worker
started with the same value: the per-head and per-PR budgets of `fix`, `fix-ci`, `bump` and
`lint-repair`, the rebase budget with the progress checkpoint that renews it, and the
allowance of provider-outage refunds. A head no agent can change is then retired after one
budget of attempts, whichever workers made them. Review counters, retry deadlines and
progress-report state stay with the worker.

Pull requests of `TauCetiProject/TauCeti` keep their counters at the top of the directory, and
those of another GitHub repository named by `TAUCETI_REPO` in `github/<owner>/<name>/`, in
lower case. A Forgejo source keeps them in `sources/<digest>/`, where `<digest>` is the name of
that source's state directory: it is derived from the repository and its native ID, so every
worker of every host working that repository shares it, and pull request N on Forgejo never
shares a budget with pull request N on GitHub. Subdirectories take the top directory's mode.

Set it in the environment the workers start from, or in each worker's `env` table. A charge
or refund takes an exclusive `flock` on the directory, which must be on a local filesystem,
and synced writes. A stage checks its budgets and charges its attempt under one lock, to all of its
counters or to none, so a candidate surveyed before another worker spent the last attempt is skipped
at dispatch. A refund hands back only what the refunding process charged, so it leaves a peer's
concurrent attempt counted. A worker closes its spent pull request only on attempts whose stage has
ended, counted under the same lock; one whose worker was stopped or died mid-stage stays charged but
never counts as ended, so that head is not closed automatically.

If a file cannot be written, an attempt that could not be charged is not made, and its round ends with
the error. A refund is tried again when the stage ends; if that fails too, the attempt stays charged
but does not count as ended. So a full or failing disk can use up a budget early, which a reset
(below) puts right, but it does not close a pull request.

A counter file holds the number of attempts charged and, after it, a stamp that repeats the number and
names the budget's generation. Only a missing file counts as zero. While a file exists but cannot be
read, or holds anything else, workers start no attempt on that budget, refund nothing to it and leave
the file as it is; the log names the pull request and the counter. An attempt that ends meanwhile stays
charged but does not count as ended.

To start a budget again, delete its file; to give back some of its attempts, or to repair the file,
write the number alone. Workers need not be stopped first. The next charge begins a new generation, and
an attempt still in progress from an earlier one belongs to that one: it is not refunded to the new
budget, and its end does not count there. Take the lock on the file's directory for the change, so that
a worker writing the same counter at that moment does not undo it:

```
flock /srv/tauceti/attempts rm /srv/tauceti/attempts/ci-pr-1234
```

Without the lock the change may be undone, and the budget goes on as before. A worker that has already
made its last check of a spent budget still closes the pull request, whose branch is kept.

The count of ended attempts beside it (`done-*`) needs no change. No more of the attempts that ended
before the reset still count than the number written, and none after a deletion, so those neither close
the pull request nor make a new attempt the last; the next charge corrects the count. An unreadable
`done-*` count only keeps the pull request from being closed; the first charge after a reset removes it.

Counter files take the directory's read and write bits. Workers running as different users
share a budget through a directory their common group can write, with the setgid bit so new
files carry that group and without the sticky bit so one user can replace another's file:

```
install -d -m 2770 -g <group> /srv/tauceti/attempts
```

Counts a worker already holds in its own state are not carried over: the shared directory
starts empty, so a head retired before the change gets one fresh budget.

## Codex accounts

`--account EMAIL_OR_ID` (or `TAUCETI_ACCOUNT`) requires the Codex credential to
belong to a particular account, and exits the round before spending anything if
it does not. It checks; it never switches. This is Codex-only because its
credential carries the account identity, where `codex login status` prints only
"Logged in using ChatGPT". `tauceti doctor` shows which account the current
credential is for.

To change accounts outright, `codex logout && codex login`. Two things to know:
the browser flow has no account picker, so it completes as whichever ChatGPT
account your browser is already signed into, and `codex logout` revokes the old
session rather than merely forgetting it locally.

To run TauCeti on one account while your interactive `codex` keeps another, give
it a private credential directory instead of logging out:

```bash
CODEX_HOME=~/.codex-tauceti codex login
CODEX_HOME=~/.codex-tauceti tauceti work --agent codex --account you@example.com
```

## Environment variables

Each flag overrides its matching variable. A provider-specific pacing curve is
more specific than the global curve even when inherited: `TAUCETI_PACE_CLAUDE`
still applies beside `--pace`. Use `--pace-claude=` (or `pace_claude = ""` in
workers.toml) to clear that override and return Claude to the global curve.
Most variables are tuning knobs with sane defaults.

| Variable | Default | Effect |
| --- | --- | --- |
| `TAUCETI_AGENT` | `auto` | Default for `--agent`. |
| `TAUCETI_ACCOUNT` | _(unset)_ | Default for `--account`. |
| `TAUCETI_GITHUB_ACCOUNT` | _(unset)_ | GitHub login to select and verify for the dashboard, status, doctor, and work commands. |
| `CODEX_HOME` | `~/.codex` | Codex config/credential source. Point it at a private directory to give TauCeti its own Codex account without disturbing the one your interactive `codex` uses. |
| `TAUCETI_WORKER_ID` | _(unset)_ | Pin the id; when unset, `work` takes the lowest free `workerN`. |
| `TAUCETI_FORK` | auto-created | Point at an existing fork instead of the one the worker creates. |
| `TAUCETI_BUMP_PUSH_SERVICE` | _(unset)_ | The queue service URL (`https://...`). When set and the account cannot push to TauCeti, the worker tends automatic Mathlib bump PRs and `git-safe-push` stages their repairs on the worker's fork for the service to push with its App; see [bump pushes](queue/bump-push.md). |
| `TAUCETI_ROADMAP_ONLY` | _(unset)_ | The single roadmap area or umbrella for `--roadmap-only`. Unset = a fresh random area each round (falls back to all areas if the list can't be fetched); `""` = the agent chooses the area. |
| `TAUCETI_ROADMAP_SKIP` | _(unset)_ | Comma-separated roadmap areas to exclude, for `--roadmap-skip`. |
| `TAUCETI_ALL_ROADMAPS` | `0` | `1` for `--all-roadmaps`. |
| `TAUCETI_ROADMAP_TARGETS` | _(unset)_ | Path of the operator target list, for `--roadmap-targets`; blank means no list. |
| `TAUCETI_ROADMAP_TARGETS_FALLBACK` | `0` | `1` is the same as `--roadmap-targets-fallback`. |
| `TAUCETI_GOAL` | _(unset)_ | The goal name, for `--goal`; blank means no goal. |
| `TAUCETI_GOAL_ONLY` | _(unset)_ | `1` for `--goal-only`. |
| `TAUCETI_ROADMAP_LISTS_REF` | _(unset)_ | Branch of the roadmap repository to read the roadmap checkout from instead of its default branch, typically `lists` (see [goals](target-lists.md#goals)). A plain branch name; unset, blank or anything else means the default branch. A remote that does not list the branch means the default branch; a failed refresh keeps the last snapshot, and with none kept, goal rounds assign nothing until one is fetched. |
| `TAUCETI_CREDIT_FORGE` | `github` | Whose shared claims repository holds [credits](credits.md): `github` or `forgejo`. |
| `TAUCETI_AUDITS_PER_DAY` | `30` | Section audits one auditor account records in a day; `0` turns audits off. See [the audit queue](audit-queue.md#daily-budget). |
| `TAUCETI_AUDITS` | _(unset)_ | `1` for `--audits`: run [audit rounds](audit-queue.md#audit-rounds), one section assessment and its pull request per round, paced over the day by `TAUCETI_AUDITS_PER_DAY`. |
| `TAUCETI_AUDIT_GOALS` | _(unset)_ | Comma-separated goals whose sections audit rounds queue; unset or blank means every goal of the lists checkout whose items file is a work list. |
| `TAUCETI_AUDIT_TOOL` | _(unset)_ | A command line run in place of `tauceti-progress` for audit rounds' `audit` steps, for an audit command not yet in the pinned `TAUCETI_PROGRESS_REF`; unset runs the pinned build. |
| `TAUCETI_PROGRESS_COMMIT_SOURCES` | `forgejo:https://git.taucetiproject.org/TauCetiProject/TauCeti@1` | Progress's variable, read with its default: the repositories whose merges land on the content repository's mainline, each with its native ID. Audit rounds cite target markers on their pull requests by qualified key; set it as the assessments gate has it. |
| `TAUCETI_EXTRA_ROADMAP_PROMPT` | _(unset)_ | Operator guidance for roadmap rounds, for `--extra-roadmap-prompt`. |
| `TAUCETI_ROADMAP_EXTRA_IDENTITIES` | _(unset)_ | Comma-separated extra GitHub logins whose claimed intentions count as the worker's own. |
| `TAUCETI_RESPECT_CLAIMS` | `true` | Whether roadmap workers avoid others' claimed intentions; `false` is the same as `--ignore-claims`. |
| `TAUCETI_OWN_BRANCHES` | _(unset)_ | Regular expression naming the head branches to maintain and count, for `--own-branches`. |
| `TAUCETI_PROGRESS_STRATEGY` | _(unset)_ | `threshold`, for `--progress-strategy`. |
| `TAUCETI_PROGRESS_MAX_OPEN` | `2` | Progress reports of this account, open or being written, at which a `threshold` worker stops planning, for `--progress-max-open`. |
| `TAUCETI_PROGRESS_SKIP` | _(unset)_ | Comma-separated roadmap areas never reported on, for `--progress-skip`. |
| `TAUCETI_REACTIONS` | `1` | `0` is the same as `--no-reactions`. |
| `TAUCETI_FULL_QUALITY` | `1` | `0` is the same as `--not-full-quality`: agents run only quality-pass checks Q1, Q2 and Q5. |
| `TAUCETI_ROADMAP_REPORT_LABEL` | _(unset)_ | Label of the open library issue, on the round's own forge (GitHub or Forgejo), that collects [roadmap reports](roadmap-reports.md) from authoring rounds that open no PR. A short plain name (letters, digits, `.`, `_`, `:`, `-`; at most 50 characters); unset, empty or anything else, the prompt does not mention it and nothing is posted. |
| `TAUCETI_FORGEJO_CLAIM_REPO` | per content repository | Testing override (`owner/name`) for where native Forgejo leases, review and branch, live; read by TauCetiTools, so the review engine follows it too. By default leases on TauCetiProject/TauCeti pull requests live in TauCetiProject/tauceti-claims on the same Forgejo, and other content repositories lease in themselves; naming the content repository keeps leases there. Leases elsewhere do not exclude each other, so production leaves it unset. A malformed value, or a lease repository that cannot be read, makes leases unavailable rather than moving them. |
| `TAUCETI_FORGE_LEASE_SLOTS` | `4` | Most lease attempts the host runs at once on a native forge (Forgejo), review and branch leases together; a review holds its slot only until the review engine reports the lease outcome, a branch lease only while it is being taken. Anything but a positive integer means the default. GitHub leases are not limited. See the README, "review lease" back-off. |
| `TAUCETI_CLAIM_UNREACHABLE_WAIT_S` | `600` | Seconds a worker defers claimed work while its claim namespace is unreachable before running it unclaimed; `0` never waits. |
| `TAUCETI_PR` | _(unset)_ | Comma-separated pull request numbers for `--pr`. |
| `TAUCETI_QUOTA_CMD` | — | Default for `--quota-cmd`. |
| `TAUCETI_AUTO_REFRESH` | _(unset)_ | `1` is the same as `--auto-refresh`. |
| `TAUCETI_CODEX_AUTO_REFRESH` | _(unset)_ | `1` lets the worker renew the operator's Codex access token when it expires. It asserts the worker is the only process that renews that `auth.json`: an interactive `codex` sharing the file spends the same single-use refresh token without TauCeti's lock. `--auto-refresh` does not turn it on; set it in a worker's `env` table. Any value but `1`, `0` or empty stops the worker at startup. See [quota and pacing](quota.md). |
| `TAUCETI_CODEX_REFRESH_PLANS` | _(unset)_ | Comma-separated Codex plan names that `TAUCETI_CODEX_AUTO_REFRESH` renews beyond its built-in list when the Codex configs do not set `cli_auth_credentials_store = "file"` explicitly, for example `edu_pro`. A malformed value stops the worker at startup. See [quota and pacing](quota.md). |
| `TAUCETI_CLAUDE_USAGE_CREDENTIALS` | _(unset)_ | A second Claude login, as a config directory or a credentials file, that the pacer reads usage with. For workers whose agents run on a `claude setup-token` token; see [quota](quota.md#agents-on-a-setup-token-a-separate-usage-login). |
| `TAUCETI_PACE` | _(unset)_ | Pacing curve for `--pace` (`time%:budget%` points); unset = `60:40`. |
| `TAUCETI_PACE_CLAUDE`, `TAUCETI_PACE_CODEX`, `TAUCETI_PACE_AGY` | _(unset)_ | Pacing curve for `--pace-claude` / `--pace-codex` / `--pace-agy`; unset or empty = that provider follows `TAUCETI_PACE`. |
| `TAUCETI_STREAM` | — | `1` is the same as `--stream`. |
| `TAUCETI_VERIFY_IMMUTABLE_INSTALLATIONS` | unset | JSON mapping of absolute resolved installation paths to publisher provenance tokens. Only validated read-only installations use compact cached identities; writable inputs retain full validation. See [verification](verification.md). |
| `TAUCETI_VERIFY_LAZY_BUILD` | unset | `1` is the same as `tauceti verify --lazy-build`: fetch only the cache map and build the changed modules and their importers. See [verification](verification.md#lazy-build). |
| `TAUCETI_VERIFY_LAZY_IDLE_S` | `1800` | Seconds of silent build log after which a lazy build is stopped as incomplete (`stalled`); `0` never. |
| `TAUCETI_VERIFY_HELPER` | `0` | V0 dispatch remains the default. Set `1` only for an opt-in natural canary; helper CLI and receipts are available independently. Dispatch changes preserve running helpers and recovery jobs. |
| `TAUCETI_VERIFY_CACHE_DIR` | actual host identity under `/tmp` | Shared immutable-installation identity cache; no verification admission limit. Bubble mounts it automatically. |
| `CLAUDE_CONFIG_DIR` | `~/.claude` | Claude config/credential source (account switching; Bubble uses a private transient handoff on macOS). |
| `ELAN_HOME` | login user's `~/.elan` | Lean toolchains, shared by every worker: an install takes a lock and lands by rename. |
| `MATHLIB_CACHE_DIR` | `<worker state>/.cache/mathlib` | Where this worker downloads Mathlib artifacts. Private, because `lake exe cache get` takes no lock; finished files are exchanged with the machine pool by hardlink before each round. |
| `TAUCETI_MATHLIB_POOL` | `$XDG_CACHE_HOME/mathlib`, else login user's `~/.cache/mathlib` | The pool those hardlinks go to and come from. |
| `LAKE_CACHE_DIR` | `<worker state>/.cache/lake` | Lake's own build-output cache. Per-worker: unlike a toolchain install it is written throughout a build. |
| `TAUCETI_LAKE_STORE_CAP_GIB` | unset (no cap) | Cap on the bytes a worker's default `LAKE_CACHE_DIR` holds alone; overrides `cap_gib` in `<workers state>/lake-store.json`. See [workers](workers.md), "Capping each worker's Lake store". |
| `TAUCETI_LAKE_PRUNE` | `1` | `0` turns off the between-rounds prune of a worker's default Lake store. `TAUCETI_LAKE_PRUNE_PER_PASS` (`50000` names), `_BUDGET_S` (`120`), `_REVISIONS` (`4` newest revision maps kept), `_GRACE_H` (`2`), `_LOCAL_AGE_H` (`24`), `_ARTIFACT_HOURS` (`6`) and `_REST_MIN` (`30`) tune it. See [workers](workers.md), "Pruning each worker's Lake store". |
| `TAUCETI_ABANDONED_REVIEW_WORK_PER_RUN` | `8` | Unreconcilable review scratch directories (no publication receipt or review context, last record 7 days old) whose inputs one cleanup command removes; `0` keeps them. See [workers](workers.md). |
| `LAKE_CACHE_MAX_REVS` | `100` | Maximum revision history searched for published TauCeti artifacts; `0` searches all history. Host coding rounds warm both their selected branch and current main, and wait rather than start when the revision found has different dependencies (see [workers](workers.md), "Waiting for a matching TauCeti cache"). |
| `LAKE_ARTIFACT_CACHE` | `1` | Keep local build outputs in Lake's artifact store so later rounds can reuse them. |
| `LAKE_RESTORE_ARTIFACTS` | `1` | Copy artifact-store hits into the build directory for TauCeti's post-build audits. |
| `TAUCETI_CLAUDE_CMD` | `claude` | The `claude` executable for host rounds; split as a shell word list, the usual flags appended. |
| `TAUCETI_AGY_CMD` | `agy` | The `agy` executable for host rounds and usage queries; split as a shell word list, the usual flags appended. |
| `TAUCETI_GROK_CMD` | `grok` | The `grok` executable for host authoring rounds; split as a shell word list, the usual flags appended. |
| `TAUCETI_GROK_HOME` | login user's `~/.grok` | Grok Build CLI home to take the login from; otherwise `GROK_AUTH_PATH` or `GROK_HOME` locates it, as for `grok` itself. A leading `~` is expanded in all three. An isolated worker copies only its `auth.json`, once, into its own home; after signing in to another account, use a fresh `--worker-id`. An `auth.json` that is empty or holds only an API key is not a login. |
| `TAUCETI_GROK_BILLING` | _(unset)_ | `api` makes Grok use `XAI_API_KEY` even when a `grok login` is present. Any other value is an error. Otherwise the key is ignored then, so that a subscription worker cannot bill it, and Grok's own `GROK_DISABLE_API_KEY_AUTH` is set, which also blocks an xAI key in `auth.json` or `config.toml`. A login that exists but cannot be read, or copied for an isolated worker, stops Grok rounds. Without a login the key is always used; if it is unset too, or `GROK_DISABLE_API_KEY_AUTH` or `GROK_FORCE_LOGIN_TEAM_ID` forbids it, rounds stop before claiming work. Grok rounds keep only these inherited `GROK_*` variables: the gateway URLs `GROK_CLI_CHAT_PROXY_BASE_URL`, `GROK_XAI_API_BASE_URL`, `GROK_MODELS_BASE_URL` and `GROK_MODELS_LIST_URL`, `GROK_EXTRA_CA_BUNDLE`, `GROK_OIDC_*`, `GROK_OAUTH2_*`, `GROK_FORCE_LOGIN_TEAM_ID` and `GROK_DISABLE_API_KEY_AUTH`. |
| `TAUCETI_AGY_HOME` | login user's `$HOME` | Antigravity config/credential source home (preserves access across isolated worker homes; checked file-first for `.gemini/antigravity-cli/antigravity-oauth-token`). |
| `TAUCETI_AGY_LINUX_BIN` | resolved `agy` binary | Override path to a Linux ELF `agy` binary mounted read-only into Bubble when the host CLI is not directly usable inside Linux containers. |
| `TAUCETI_INHERIT_CLAUDE_CONFIG` | _(unset)_ | `1` gives an isolated worker your own `CLAUDE.md`, `settings.json`, and skills instead of its own. Off by default: a round should not depend on whose config dir it ran from, and personal instructions can contradict the task prompt. |
| `TAUCETI_AUTHORING_CODEX_MODEL` / `TAUCETI_AUTHORING_CODEX_EFFORT` | `gpt-6.2-sol` (`gpt-6.1-sol` → Luna fallback) / `high` | Codex authoring profile. An explicit model disables automatic fallback; unrelated host configuration remains available. |
| `TAUCETI_AUTHORING_CLAUDE_MODEL` / `TAUCETI_AUTHORING_CLAUDE_EFFORT` | `claude-opus-5-6` (`claude-sonnet-5-6` → `claude-opus-5-5` fallback) / `high` | Claude authoring profile; the default is an exact model rather than the moving `opus` alias. An explicit model disables automatic fallback. |
| `TAUCETI_CLAUDE_MODEL` | `claude-opus-5-6` | Claude review-model override. Host and Bubble reviews explicitly pass the same default model as authoring, without its fallback; authoring overrides remain independent. |
| `TAUCETI_AUTHORING_KIRO_MODEL` / `TAUCETI_AUTHORING_KIRO_EFFORT` | `gpt-5.6-sol` / `high` | Exact Kiro authoring profile. `claude-opus-5` selects Opus; Kiro Auto is never used. |
| `TAUCETI_AUTHORING_GROK_MODEL` / `TAUCETI_AUTHORING_GROK_EFFORT` | `grok-4.7` / `high` | Grok Build authoring profile. |
| `TAUCETI_REVIEW_CODEX_MODEL` | engine policy | Optional Codex review-model pin, independent of the authoring model. Unset preserves the review engine's own default and fallback. |
| `TAUCETI_REVIEW_KIRO_MODEL` | `gpt-5.6-sol` | Exact Kiro review-model pin, independent of authoring. |
| `TAUCETI_CODEX_MODEL` | _(deprecated)_ | Legacy fallback for the Codex authoring model only. Prefer `TAUCETI_AUTHORING_CODEX_MODEL`. |
| `DEEPSEEK_MODEL` / `MINIMAX_MODEL` | `deepseek/deepseek-v4-pro` / `minimax/minimax-m3` | OpenRouter model ids for those agents. |
| `OPENROUTER_API_KEY` | — | Required for `--agent deepseek\|minimax`; staged read-only into the bubble. |
| `OPENROUTER_MANAGEMENT_KEY` | — | Optional management key for account-wide `tauceti usage` credit totals; never passed to an agent. |
| `KIRO_API_KEY` | browser login | Optional headless Kiro credential. TauCeti isolates the browser store when set so the key wins deterministically. |
| `TAUCETI_KIRO_HOME` / `TAUCETI_KIRO_DATA_DIR` | per-worker when isolated | Internal redirects for Kiro settings and its platform-native browser-auth SQLite store. |
| `TAUCETI_KIRO_BURN_RATE` / `TAUCETI_OPENROUTER_BURN_RATE` | _(unset)_ | Observability-only default burn rates for `tauceti usage`; never used by the loop pacer. |
| `PI_RUN` | `~/.claude/skills/pi/scripts/run.sh` | The `pi` runner for OpenRouter agents on the host. |
| `TAUCETI_AUTHORING_PI_PROVIDER` / `TAUCETI_AUTHORING_PI_MODEL` / `TAUCETI_AUTHORING_PI_EFFORT` | required / required / `high` | Profile for `work --agent pi`. CLI overrides are `--provider`, `--author-model` and `--author-effort`. |
| `PI_CODING_AGENT_DIR` | Pi's `$HOME/.pi/agent` | Absolute Pi configuration directory to use across Worker home isolation. |
| `TAUCETI_BUBBLE` | `bubble` (else `uvx` for dry-run probes only) | Override the Bubble executable. |
| `TAUCETI_BUBBLE_HOME` | per-worker cache dir | Override the private bubble home. |
| `TAUCETI_REVIEW_ENGINE_DIR` | — | Use a local `tauceti-review` checkout instead of fetching the engine. |
| `TAUCETI_POLL` | `300` | Seconds between quota checks while the loop waits. |
| `TAUCETI_ROUND_TIMEOUT` | `21600` | Hard safety cap per round (seconds), against a hung agent or tool: the loop kills the round's process group and abandons the round. Work, including verification, finishes inside the round; nothing is checkpointed or continued. |
| `TAUCETI_INTERROUND` | `2` | Minimum gap after a productive round (seconds). |
| `TAUCETI_ROUND_LOCK_WAIT` | `120` | How long a loop's round waits for its worker's `round.lock` (seconds), held briefly by another worker removing this worker's leftover worktree or by a round still finishing after a loop restart. A round that still finds it held exits as a claim collision, without failure backoff. |
| `TAUCETI_BACKOFF_BASE` / `TAUCETI_BACKOFF_MAX` | `30` / `900` | The escalating no-progress back-off (seconds). |
| `TAUCETI_PROGRESS_GAP` | `28800` | Minimum gap between progress prose attempts (seconds; eight hours by default). Mechanical documentation retries do not spend this window. |
| `TAUCETI_PROGRESS_POLL` | `3600` | Under `--progress-strategy threshold`, the longest wait between two plans when none found a roadmap to report on (seconds). |
| `TAUCETI_GH_MIN_BUDGET` | `200` | GitHub requests (REST core and GraphQL) the loop requires before launching a round; below it on either bucket, the loop waits for the hourly reset. A loop dedicated to `overlap-scan` requires only REST core. |
| `TAUCETI_OVERLAP_BATCH_COMMITS` | `160` | First-parent Mathlib commits examined per overlap-scan conversation; `--overlap-batch-commits` overrides it. Calibrated with Codex `gpt-6.1-sol` at high effort. |
| `TAUCETI_OVERLAP_RECLAIM_DAYS` | `5` | Days a contributor's `awaiting-author` overlap fix PR may go without a push before overlap-fix reclaims its issue with a new PR crediting it; `0` disables. See [Mathlib overlap maintenance](mathlib-overlaps.md). |
| `TAUCETI_OVERLAP_SNAPSHOT_PRUNE_HOURS` | `24` | Hours an unpinned overlap source snapshot must sit before it is removed. Invalid values are logged and ignored. Set it in a worker's `env` table. |
| `TAUCETI_GH_PROXY_WAIT` | `900` | Maximum host child `gh` quota wait, capped at 900 seconds to preserve the round deadline. |
| `TAUCETI_GH_FALLBACK_SHARE` | `0.5` | Fraction of the account's remaining GitHub quota per hour one host may spend on direct reads while the state service is unavailable. |
| `TAUCETI_GH_RESET_JITTER` | `120` | Maximum random delay (seconds) added to a wait for a GitHub quota reset. |
| `TAUCETI_GITHUB_SHARED_DIR` | `state/github-shared` | Stable cross-worker cache, quota state, host gh wrapper and HTTP accounting directory. |
| `TAUCETI_SHARED_ATTEMPTS_DIR` | _(unset)_ | Directory holding the repair attempt budgets for every worker that names it, in place of each worker's own state. See [shared attempt budgets](#shared-attempt-budgets). |
| `TAUCETI_GITHUB_CACHE_BYPASS` | _(unset)_ | Set to `1` to bypass shared cached reads for diagnosis. |
| `TAUCETI_META_TTL` | `120` | How long a cached scoreboard stays fresh (seconds). |
| `TAUCETI_INCIDENTS_DIR` | _(unset)_ | Directory, shared by a fleet's workers, for [incident records](incidents.md): a `rebase`, `fix`, or `fix-ci` round that left nothing on GitHub writes the agent's final message there, and a spent attempt budget is noted once per head. Unset writes nothing. |
| `TAUCETI_HOLD_DECLINED` | _(unset)_ | `1` keeps a stage off a pull request head that such a `declined` record names, until the head moves or the record is deleted. Needs `TAUCETI_INCIDENTS_DIR`. |
| `CLAIM_REPO` | automatic | The repository holding this worker's cooperative claim leases. Without an override it is the shared namespace `TauCetiProject/tauceti-claims` once your account can push there, and your own fork until then. See [the claim namespace](#the-claim-namespace). |
| `CLAIM_TTL` / `CLAIM_HEARTBEAT` | `1500` / `300` | Branch-claim lease TTL and heartbeat interval (seconds). The claim a free-choice roadmap agent takes itself is not renewed and lasts the longer of `CLAIM_TTL` and `TAUCETI_ROUND_TIMEOUT`. |

Worker configuration paths (`TAUCETI_WORKERS_CONFIG`, `TAUCETI_CONFIG_HOME`,
`TAUCETI_WORKERS_STATE_DIR`, `TAUCETI_RUNTIME_DIR`) are documented in
[the workers documentation](workers.md).

## Claude API billing and grants

`work --agent claude --claude-billing api` selects API-key authentication instead
of subscription quota pacing. Supply `ANTHROPIC_API_KEY` or
`--anthropic-api-key-file PATH`. Add `--budget` to consult the user-level grant
ledger immediately before each paid Claude invocation. These settings are
propagated through loop children, managed workers, reviewers, and Bubble.

API billing rejects subscription pacing controls, including nonempty inherited
`TAUCETI_PACE`, `TAUCETI_PACE_CLAUDE` and `TAUCETI_PACE_CODEX`. Clear them in the
environment or with their matching blank flags (`--pace=`, `--pace-claude=`,
`--pace-codex=`) before starting an API worker.

`tauceti budget --grant USD` adds credit; `--set-grant USD` sets the current
balance through an adjustment; `--grant-rate USD_PER_HOUR` changes automatic
replenishment. `budget` queries current state, `--json` emits structured state,
and `--log` shows accounting history. Corrections use
`--reconcile INVOCATION --cost USD --note TEXT`.

Grants never interrupt active sessions. Completed costs may create a deficit,
and estimated pending costs reduce the amount available for new admissions.
A missing receipt stays unresolved with its existing estimate reserved for later
reconciliation; it does not independently block funded workers or replacement
calibration sessions. Cold-model reservations use at least $1 or the largest
of the last 20 recorded costs across all models. An unsettled resumed invocation
pauses only explicit resumption of that same provider session. Recover its
cumulative receipt before resuming; cost-only reconciliation does not restore
its cumulative accounting baseline.
See [the complete budget design](api-budget-plan.md) for state paths, recovery,
and estimated-cost semantics.

### Progress report strategy

By default a progress round starts when TauCetiProgress's `due` check says the project-wide cadence
has elapsed, and its `plan` then takes the busiest roadmap.

`--progress-strategy threshold` (`progress_strategy = "threshold"` in `workers.toml`) runs
`plan --strategy threshold` instead, which decides per roadmap from its merged pull requests and
the days since its last report. That strategy has no `due` check, so the survey asks nothing of
GitHub and the round's own `plan` is the poll. A plan that chooses nothing records every roadmap's
standing in `state/progress/table.json`, and the next plan waits for the time that table names,
at least ten minutes and at most `TAUCETI_PROGRESS_POLL` seconds (new merges can make a roadmap
qualify sooner than the table could know). The plan reads closed pull requests through the same
host-wide label cache as the default plan.

Before planning, a `threshold` round counts its GitHub account's reports: the open pull requests
in the roadmap repository whose head branch starts with `progress/`, and the reports the account's
other rounds are writing, which hold `progress-report/<roadmap>` claims naming the account (a round
renews its claim while the report is written). A report that is open and still claimed counts once.
At `--progress-max-open` (default 2) it plans nothing and looks again ten minutes later; the
suppression reason names the reports. When either listing fails it also plans nothing.
The worker does nothing to a report once it is open, so one the merge gate never lands holds its
place until someone closes it.
A report that was already written and is waiting to be published is published regardless, unless
its round's claim may have run out while it was written: renewal can fail for a whole term (a
claims outage), and other rounds then stop counting the report. Such a round counts again under
the `progress` claim before it publishes, as it does before it writes if its claim ran out while
it prepared. Without a place it writes nothing, and a report it has already written is kept and
waits (the survey says it is waiting for a place under `progress_max_open`) until a later count
finds it one. A published report clears the eight-hour attempt gap, which then spaces only failed attempts. The
count and the plan run under the `progress` claim, and the chosen report is then written under its
roadmap's claim, as under the default strategy, so workers that share a claim namespace take turns
choosing and do not write the same report twice.

`--progress-skip` passes `--skip-area` to `plan` under either strategy.

These settings need a TauCetiProgress revision whose `plan` has the flags. The default
`TAUCETI_PROGRESS_REF` has them; any other `TAUCETI_PROGRESS_REF`, or a fork named by
`TAUCETI_PROGRESS_REPO`, must too. On a revision without
them the first plan fails with a message naming the revision, and progress rounds stay suppressed
with that reason until the pin changes, the settings are removed, or the named state file is
deleted. With all three settings unset the progress phase runs exactly as before.

### Progress documentation deployment waits

Before launching a progress writer, the worker runs `plan` and `facts` together up to three times.
Each attempt uses a fresh isolated documentation cache. A typed generation-change result (tool exit
76), or an older facts diagnostic naming two different builds, retries only these mechanical stages.
Persistent churn reports `waiting-documentation` (worker exit 79) and defers progress for 60 seconds,
then 5, 15 and at most 30 minutes on repeated churn, without
advancing the report attempt timestamp, spending PR repair allowances, or escalating failure backoff.
The scheduler can select other work during this cooldown. Other plan/facts/prompt errors remain specific
failures with a separate mechanical retry delay preserving the existing eight-hour error spacing.
A not-due recheck suppresses planning for the ordinary due-cache TTL; a parked window uses the
existing eight-hour attempt spacing. The published cursor changes only through normal
report publication, so the next ordinary replan covers the same unadvanced history.

Every completed plan, facts, prompt and apply command keeps labelled stdout/stderr in private
`progress-<stage>-*.log` files beside the round logs. Mechanical attempt plans/facts live under
`state/progress/mechanical/attempt-*`; a failed attempt does not overwrite coherent artifacts or prose.
Recent mechanical traces are bounded to 20 directories; archives containing prepared inputs or prose are retained.
When a new coherent plan/facts identity changes, previous inputs and prose are archived there before
prose is invalidated. Each writer uses fresh output paths under `state/progress/writing/`; existing prose
cannot satisfy a new writer launch. Mechanical tool timeouts fit the remaining round deadline. Deadline exhaustion reports
`waiting-progress-preparation` without increasing the churn or error counters, and no paid writer
starts with less than five minutes remaining. A durable writing marker prevents older fork intents
from adopting retained bodies from an unsuccessful fresh writer attempt. Prepared publication receipts resume apply with their existing prose and version.
Rolling back the tool pin preserves these artifacts and the published cursor.
