# Worker operation across GitHub and Forgejo

TauCeti workers look only at GitHub unless Forgejo is explicitly enabled with a
flag. The defaults are `--github --no-forgejo`. This keeps existing workers on
GitHub while an operator supervises individual Forgejo trials. Review and repair
follow each selected PR's original forge. Native user IDs determine ownership
on Forgejo. New authored PRs default to GitHub independently of discovery.

```sh
tauceti work --dry-run                       # GitHub only
tauceti work --forgejo --dry-run             # GitHub and Forgejo
tauceti work --forgejo --loop --worker-id supervised-forgejo
tauceti work --no-github --forgejo --pr 2 --only review
tauceti work --forgejo --new-pr-forge forgejo # Both inputs; new PRs on Forgejo
tauceti status --forgejo --json
```

`--github`, `--no-github`, `--forgejo`, and `--no-forgejo` independently enable
or disable discovery on each source. Each switch takes effect for the current
invocation and its loop children. Repeating opposite switches uses the last
one. Disabling both sources is an error. The switches also work before a
subcommand and select discovery in the bare dashboard.

`--new-pr-forge github|forgejo` independently chooses the destination for new
PRs. Numeric `--pr` targets require a single selected source, so a native target
uses `--no-github --forgejo`. With no source flags, numeric targets use GitHub.
The old `--forges` selector remains an undocumented compatibility alias and
cannot be combined with the new source switches. Inherited runtime source
variables do not enable Forgejo in a new invocation; loop children receive
explicit flags from their parent.

Native Forgejo content configurations remain available with shared roadmap,
rubric, tool, and archive repositories on GitHub, and require explicit source
flags as above.

## Forgejo access

Authenticated native work needs a private token with `read:user`,
`read:organization`, `write:repository`, and `write:issue` scopes. The `issue`
scope covers PR discussion reads and comments. `read:organization` lets the
worker list the Forgejo `reviewers` team, which decides whether it reviews
(Scoreboard signers, below). Without it Forgejo refuses the listing even to a
member of the team, so the worker leaves Review out and `--only review` refuses
to start, while its other work goes on, and joining the team later changes
nothing. Forgejo cannot add a scope to an existing token: if yours was
created without `read:organization`, create a new token with all four scopes,
put it in the token file, and delete the old one. The server enforces repository
permissions and protected-branch rules for each write.

```sh
export TAUCETI_FORGEJO_ORIGIN=https://git.taucetiproject.org
export TAUCETI_FORGEJO_REPO=TauCetiProject/TauCeti
export TAUCETI_FORGEJO_REPOSITORY_ID=1
export TAUCETI_FORGEJO_TOKEN_FILE="$HOME/.config/tauceti-forgejo/worker-token"
```

When the fleet's Forgejo account changes, set
`TAUCETI_FORGEJO_ADOPTED_AUTHOR_IDS` to the previous account's numeric user ID
(comma-separated for several). The worker then maintains those authors' open
PRs whose branches are in this repository as if they were its own: fixes,
review responses, rebases and closing superseded work. Authoring pressure
(`max_open_prs`) and the "mine" status counts still cover only PRs the current
account opened. PRs from the previous account's fork are not adopted. A
malformed value stops the worker at startup.

Set `TAUCETI_FORGEJO_RECOVERY_AUTHOR_IDS` to the merge queue's Forgejo publisher ID
(comma-separated for several) to act on its refusals. A PR labelled `needs-rebase` whose
comment from such an author begins ``Merge-queue recovery for head `...`: `` and carries a
`<!--tauceti-rebase:v1 HEAD-->` line for the current head then gets an integration-repair rebase
round under the ordinary rebase budget, with the request as its brief, even when Forgejo reports
no conflict. Unset, no Forgejo recovery request is trusted.

The same IDs are the only accounts whose `build` commit status a worker trusts on Forgejo. The
merge queue builds each Forgejo PR head that is not `self-tested` on the project's self-hosted
Fleet PR runners, dispatched through GitHub Actions as a `main-integration` build
(`tauceti_queue/forgejo_pr_build.py`), and posts the result as `build` (TauCeti decision 215).
With the IDs set and `TAUCETI_FORGEJO_PR_CI=1` (turn it on once the queue posts `build`), a survey
reads that status for each non-draft, non-self-tested head (`tauceti_worker/forgejo_builds.py`;
a final verdict is read once per head and kept in `forgejo-builds.json` in the worker's state
directory). Review then waits for a green `build` or `self-tested`, as on GitHub, and a red
`build` on one of the worker's own PRs gets a `fix-ci` round. A contributor's red PR is left to
the contributor's own fleet. A `build` from any other account, a contributor fleet's included,
counts for nothing. A host's workers share each head's read for three minutes. Without the switch
or the IDs, the worker reviews Forgejo PRs without CI and runs no Forgejo `fix-ci`, as before.

The canonical instance defaults to those values. Other instances require
explicit bindings. Set `TAUCETI_FORGEJO_USER_ID` to the native user ID the
token must belong to (compared as a number, so `0017` is user 17), and each
round first checks it: a different user is an
[identity halt](workers.md#identity-halt) that stops the worker until a person
clears it, and an HTTP 401 or 403 from `GET /user` makes the worker wait and
recheck until the token is fixed. Token files must be private. A missing canonical credential
allows public Forgejo discovery. Authenticated native work becomes available
when a suitable credential is configured.

Agents use familiar `gh pr` and `gh api` commands through a source-bound wrapper
during native rounds. Explicit GitHub selections and shared-tool operations use
the GitHub CLI. Native commands validate the server, native repository ID, and
selected native account. Unsupported commands report their missing contract.

### Claim access for contributor fleets

Native review and branch leases are refs under `refs/tauceti-claims/` in
TauCetiProject/tauceti-claims on Forgejo, a small repository that holds no code and has Actions
turned off (TauCeti decision 308). A worker that cannot push there defers its native reviews and
repairs (`SourceUnavailable`), so every account that leases needs code write on it. Any active
Forgejo account is welcome: the `claims-writers` team grants code write on that one repository and
nothing else, and its members are every Forgejo account whose login is allowed, plus our fleet
accounts, minus a removal list that maintainers keep.

Nobody edits `claims-writers` by hand. On the queue host,
`tauceti-queue-forgejo-claims-access.timer` runs `python -m tauceti_queue.forgejo_claims_access`
every ten minutes. It creates the team if it is missing, adds the lease repository to it, and
makes its members exactly that set, removing anyone else, which is how the removal list takes
effect. Before changing any member it checks the team: its repositories must be exactly
TauCetiProject/tauceti-claims, it must not include all repositories, and no unit may be above read
except code, which must be write. If the team holds any other repository (TauCeti, say), broader
units or no code write, it changes nothing, logs an ERROR naming the problem and exits nonzero. It
refuses outright to act on TauCetiProject/TauCeti or on the `Owners` and `contributor-fleets`
teams, whatever its arguments say, so it never changes any other team and never grants anything
on TauCeti. It removes unwanted members before it adds the repository or any member, so neither
step can extend an excluded account's access. An empty or failed user
listing also changes nothing. Each run also logs an ERROR line while the lease repository has
Actions enabled, because native leases refuse such a repository until an owner turns Actions off.
Run it with `--dry-run` to see what it would change.

The removal list is `~/TauCetiQueue-data/forgejo-claims-removed.txt`: one Forgejo login
(case-insensitive) or numeric Forgejo user ID per line, with `#` comments. The installer seeds it,
only when absent, with the internal service accounts that never lease (`tauceti-main-sync`,
`tauceti-mirror-reader`, which is deliberately read-only, `tauceti-pr-smoke` and
`tauceti-team-sync`); after that it is edited by hand and never overwritten.

This is an accepted risk: any Forgejo user can delete or squat another client's lease. The impact
is limited to duplicated or briefly blocked work, for at most the lease lifetime (1800 seconds),
and the repository holds no code and runs no Actions. The responses to abuse are adding the
account to the removal list and, if that is not enough, running the sync with
`--rule merged-prs`, which narrows the team to the fleet accounts and the Forgejo accounts whose
GitHub sign-in ID appears in `~/TauCetiQueue-data/claims-forgejo-landers.json` (below), and with
`--github-user LOGIN` also the direct collaborators of the GitHub claim repository, still minus the
removal list.

The `contributor-fleets` team still grants contributors code write on TauCetiProject/TauCeti, for
pushing their pull request branches there (issues and pull requests stay read-only, and `main`,
`tauceti-ci/**` and `migration/github/**` stay protected against it), but lease access no longer
depends on it. Nobody edits that team by hand either. On the queue host, `tauceti-queue-forgejo-team-sync.timer` runs
`python -m tauceti_queue.forgejo_team_sync` every ten minutes, which makes the team's members
exactly the Forgejo accounts whose GitHub sign-in belongs to a direct collaborator of
`TauCetiProject/tauceti-claims`: the people TauCeti's `claims-access` workflow admitted to
shared claims on GitHub (anyone with a PR landed on either forge), minus anyone a maintainer
removed there. It matches on the GitHub user ID that Forgejo records for accounts created by
signing in with GitHub; any other Forgejo account is skipped and listed in the log. Run it with
`--dry-run` to see what it would change.

The workflow reads only GitHub, so `tauceti-queue-claims-access.timer` feeds it from the queue
host every ten minutes (`python -m tauceti_queue.claims_access`). For each Forgejo PR the
queue's ledger records as landed (up to three per ledger author), it reads the PR's poster's
numeric Forgejo user ID, once per PR (a
login can be renamed and reused; the ID cannot), and that account's GitHub user ID from the
site-admin record of a GitHub sign-in, the same field the team sync matches. It writes the
result to `~/TauCetiQueue-data/claims-forgejo-landers.json`, which the queue server publishes at
`GET /claims/forgejo-landers` and the workflow reads, inviting each listed GitHub account like
any other landed author. It also dispatches the workflow as the queue's App when the ledger
shows a landed author it has not dispatched for, and otherwise hourly: GitHub starts the
workflow's own hourly schedule only every few hours, and that schedule remains the fallback. So
a contributor's first landing, on either forge, is followed by an invitation usually within an
hour (a workflow run takes up to about twenty minutes), and once their worker accepts it, by the
Forgejo team within ten minutes more.

`services/queue/install-monitoring.sh` installs these three timers; the endpoint is part of the queue
server, which `services/queue/install.sh` updates. They read Forgejo with
`~/.config/tauceti-queue/forgejo-team-sync-token`, a token of the dedicated site-admin account
`tauceti-team-sync` limited to the `read:admin` and `write:organization` scopes (pull requests
are read anonymously). That is why lease access is a team rather than repository collaborators:
the token cannot read or change collaborators, and giving a site administrator's token
`write:repository` would let it write every repository, TauCeti included. The team sync reads GitHub with `gh auth token --user
tauceti-ai-for-science`; the dispatch uses the queue App's credentials with a token limited to
`actions: write`. See their logs with `journalctl --user -u tauceti-queue-forgejo-team-sync`,
`journalctl --user -u tauceti-queue-forgejo-claims-access` and
`journalctl --user -u tauceti-queue-claims-access`.

### Scoreboard signers

Forgejo admission counts a scoreboard only from a member of the Forgejo `reviewers` team
(`forgejo_admission_signers`). A Forgejo login is not a GitHub login, so the queue lists that team
on Forgejo rather than reusing `@TauCetiProject/reviewers`. Nobody edits it by hand either:
`tauceti-queue-forgejo-reviewers-sync.timer` runs `forgejo_team_sync --github-team
TauCetiProject/reviewers --team reviewers` every ten minutes, matching accounts by the GitHub user
ID their GitHub sign-in recorded, exactly as the claim-access sync does. A reviewer who has never
signed in to Forgejo with GitHub is skipped and listed in its log. A GitHub team with no members
empties the Forgejo team as well, and Forgejo admission then waits for a reviewer to be listed
once its last listing has aged out. Create the team once, with no
repository permissions; membership alone is what admission reads. The sync removes every member
it cannot match to a GitHub team member, and no App signs on Forgejo, so an account created on
Forgejo itself can never sign: reviews there must be posted from accounts that sign in with GitHub.

The queue lists the team with its Forgejo source account, which needs no site-administrator
rights. It finds the team in the organization's team list, which Forgejo gives every member of the
organization (its team search would show an account that is not a site administrator only the
teams that account is on, owners included), and Forgejo lists a team's members only to the
organization's owners and the team's own members: a member of the organization outside the team
is refused (403). The supported role is an owner of the organization outside `reviewers`. A plain
member of `reviewers` also works: the queue drops its own account from every listing, so it never
signs, and the sync then has to keep it (`--keep <its login>`, which the unit reads from
`TAUCETI_QUEUE_REVIEWERS_SYNC_ARGS` in `~/.config/tauceti-queue/environment`). A source account with
neither role cannot list the team: every Forgejo PR stays pending, and the queue logs the cause
once, naming the role it lacks, and shows it under `signers` in `/status`
([mixed sources](queue/mixed-sources.md)).

A worker decides whether to review on Forgejo from the same team: it lists it with its Forgejo
credential, which needs the `read:organization` scope for that (Forgejo access, above), and looks
for its Forgejo login, finding the team in the organization's team list as the queue does. An
account in the organization but not on the team is refused the team's members (403), and one
outside the organization, or a token without `read:organization`, is refused the list. Either way
the worker does not review, logs the refusal, and lists the team again only after a minute, then
after doubling waits of up to fifteen minutes, which the host's workers using that token share; a
listing ends the wait. If the organization lists no team of that name, the worker likewise does not
review and backs off, and `--only review` stops with "not reviewing: cannot see the reviewers team".
A failed listing (an outage, not an answer) is asked again after a minute, as before. `--no-github --forgejo --only review` therefore needs
no GitHub account, and a GitHub account on the host that is on the GitHub team does not stand in
for a Forgejo account that is not on the Forgejo one.

## Scheduling and recovery

Each source has separate PR identity, counters, checkout, review store, and
retained publication records. GitHub's existing paths and counters continue to
be used. Qualified native Git leases coordinate reviews and branch repair.
Existing expected-head Git pushes protect branch updates. Author target leases
use the existing shared GitHub namespace on both sources. Authoring also reads
the union of known target markers. Native reviews require write access to the
shared native claim repository (the content repository in Stage 1B).

Selection compares both inventories. Matching heads, matching roadmap target
markers, and an explicit `Origin-PR: URL` line identify copied work. Discovery
prefers the GitHub proposal when matching work is open on both sources. A copy
that names its originating Forgejo PR keeps work on that original. Each PR's
reviews and publication authority stay bound to its source.

An unavailable forge is reported independently. Verified PR work on the other
source can continue. Authoring new roadmap work requires the selected inventories
to be available so the worker can check existing targets. The compact GitHub
survey omits PR bodies, so the worker reads their target markers from the cached
GitHub open-PR inventory. A PR pushed between the two snapshots is listed there
at its other head; when that body's markers name every roadmap area the survey
saw in the PR's current markers, authoring goes ahead and treats the targets the
body names as held, while duplicate detection waits for the exact head. Listed
PRs the survey did not see, such as one opened since, also hold their targets.
A survey PR the inventory does not list, or lists with fewer marker areas, may
hold any target, so authoring waits. Open-PR pressure is
counted across both sources.

Both sources use the same scheduling policy and review coordinator. The review
engine is resolved on demand, honoring the existing configured revision and
checkout override. Source shims and installed wheels follow the same path;
the launcher needs no additional review dependency pin. Review and archive
delivery use that same resolved engine.

One preparation pipeline supplies exact source commits, matching rubrics,
history, roadmap and Mathlib context. Its Git cache fetches the two comparison
endpoints together and reuses their objects. Immutable source operations keep
strict Git settings; dependency and tool preparation permit stock Lake partial
clones and trusted local package caches. Inference receives prepared files and
provider credentials. Source credentials stay in the trusted preparation and
publication process. Failures before inference do not consume a PR's review-error
allowance.

Publication retains the rendered plan before writing. Findings are published
and read back before the scoreboard. Retrying adopts the same remote markers.
A changed head supersedes an older publication. Pending publication is reconciled
before provider selection or another paid review on that head. Failed reviews release generated source
inputs after retaining any paid plan; crash cleanup requires a stopped owner
and no surviving users. Reviews reuse the existing shared Mathlib source cache.
Small publication receipts remain alongside the existing ledger and archive
outbox. A crashed native claim may wait for its old lease to expire; each round
keeps a distinct owner nonce so a surviving process cannot be silently replaced.

## Execution coverage and validation

Native agent rounds currently run in host mode. GitHub workers retain host and
Bubble execution. A Bubble worker can discover both inventories and execute
eligible GitHub work. Native reviews report execution CI as unknown until
Stage 1C supplies trusted evidence for mixed queue admission and landing.

`tests/worker_sources.py` covers defaults, destinations, identities, duplicates,
outages, counters, and delegation to the shared coordinator. `tests/review_runtime.py`
covers runtime resolution and archive reuse. TauCetiReview's shared CLI and
publication suites exercise both source adapters with the same deterministic
reviewer, unchanged/changed-head retries, and publication recovery scenarios.
`tests/integration_forgejo_worker.py` starts stock Forgejo over HTTPS and tests
the actual token scopes, including the `reviewers` team listing, PR creation, Git
claims, source preparation, publication, retry recovery, repair selection,
replies, and stale-head refusal.

```sh
python tests/worker_sources.py
TAUCETI_REVIEW_ENGINE_DIR=/path/to/TauCetiReview \
  FORGEJO_BINARY=/path/to/forgejo python tests/integration_forgejo_worker.py
```

The native fixture uses the selected Review checkout for its recovery subprocess;
an installed Review wheel supplies Python modules but does not bundle rubrics.
An editable Review checkout is detected automatically. Normal worker rounds
resolve their engine through the shared on-demand resolver.

Finding roots retain their reviewed head; a new head receives new roots. Native
UI reply recognition uses the containing review and line location. Replies
started as a separate review, or unmarked replies to a conversation finding,
need the source-bound reply command to identify their parent reliably. The
shared native claim repository must have Actions disabled. Matching target
markers identify the same work target; contributors pursuing independent work
must give their proposals distinct target IDs.
