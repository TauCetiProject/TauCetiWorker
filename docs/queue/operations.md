# AI merge queue operations

Runbook for the queue service specified in
[`docs/redesign/specs/ai-merge-queue.md`](../redesign/specs/ai-merge-queue.md). The GitHub App and
scratch repository entries come from increment 0; the host, deployment, settings, cutover and
monitoring entries are the deployment stream of increment 1.

## GitHub App

The service acts through its own GitHub App, `TauCeti Queue`, owned by `TauCetiProject`. The
increment 0 shadow repair task and the status endpoint run on its API budget, never on a personal
account's rate limit.

The App exists: slug `tauceti-queue`, App ID `5607007`, created 2026-11-04, with the permissions and
events below confirmed from `gh api /apps/tauceti-queue`. It is installed on `TauCetiProject/TauCeti` only (installation `178451644`, verified on 2026-11-04 by
authenticating with the stored key and listing the installation's repositories). Its webhook is
`https://queue.taucetiproject.org/webhook/github`, active since 2026-11-04 22:45 UTC (Public endpoint,
step 7).

Registration is prefilled by:

```sh
uv run python scripts/tauceti_queue_github_app.py url
```

Open the printed URL as an organization owner, set a webhook secret in the form (GitHub does not
accept one through the URL), and create the App. The URL requests exactly these repository
permissions: contents write, pull requests write, issues write, checks read, statuses write,
actions write, workflows write and metadata read; and subscribes to these events: pull request,
pull request review, issue comment, status, check run, check suite, push, workflow run. Pass
`--webhook-url https://<host>/webhook/github` once the service host exists. Without it GitHub creates
the App with no webhook and discards the event subscription, so both are added on the App's settings
page later (Public endpoint, step 7); the API can edit an App webhook but not create one.

For the deployed **primary intake**, narrow the App subscriptions in
[Permissions & events](https://github.com/organizations/TauCetiProject/settings/apps/tauceti-queue/permissions):
first set **Checks** to **Read-only** (the live registration retained write access for the rehearsal
tool, while production only reads checks). GitHub automatically subscribes Apps with Checks write
access to check events. Then keep `pull_request`, `issue_comment`, `pull_request_review`, `push`, and
`status`; deselect `check_run`, `check_suite`, and `workflow_run`. This prevents future rehearsals
from publishing checks until write access is explicitly restored. The registration manifest above also supports legacy
approval intake, which still needs the review App's check notifications. Primary intake uses published
scoreboards and commit statuses; candidate CI is also polled. GitHub's App webhook REST configuration
can change the URL/secret/content type, but does not expose the event subscriptions. Event types are
selected in the App settings; the receiver filters branches, status contexts, labels and comment bodies.

On November 9, those three CI event types accounted for about 94% of processed events between
10:00 and noon AEDT. In primary mode the receiver now acknowledges them as `ignored` immediately
after signature and repository validation, without admission work, a controller lock, journal writes,
or GitHub I/O. It similarly filters branch pushes, irrelevant statuses/labels/title edits and prose.
Relevant label changes, PR lifecycle events, scoreboard edits/deletions, human Bors commands and
main pushes retain their existing handling. The `/status` webhook `ignored` counter exposes the drop.
Controller lock release wakes one eligible waiter, preserving worker endpoint priority without
broadcasting to every waiting webhook thread.

Meaningful events still run synchronously. Further overload protection should persist those events
before acknowledgement, process them with bounded workers and expose pending count/age, processing
latency and failures independently of controller health. GitHub does **not** automatically redeliver
failed webhooks. Polling reconciles missed state notifications; failed operator commands need explicit
redelivery or resubmission. Do not depend on a 5xx response to cause a retry.

After creation, generate a private key on the App's settings page and record it together with the
App ID and slug:

```sh
uv run python scripts/tauceti_queue_github_app.py save --app-id <id> --slug <slug> < ~/Downloads/tauceti-queue.*.private-key.pem
```

The credentials live in `~/.config/tauceti-queue/` on the service host, mode 0600, next to the
existing `~/.config/tauceti-bors/` layout:

| File | Content |
| --- | --- |
| `github-app.json` | App ID, slug, owner, the requested permissions and events |
| `github-private-key.pem` | the App's private key |
| `github-webhook-secret` | the webhook secret entered in the form |

Install the App on `TauCetiProject/TauCeti` and on the scratch repository
`TauCetiProject/TauCetiQueueScratch` only.

## Scratch repository

`TauCetiProject/TauCetiQueueScratch` carries the TauCeti workflow files and a small Lean library so
the cutover rehearsal (work plan stream I) can run every acceptance scenario the repository can
express against synthetic PRs. The service treats it as an opted-in repository like any other.

## Host and staging capacity

The service runs on one fleet host as a systemd user service with a single SQLite database file (WAL
mode) and a public HTTPS endpoint for webhooks through a Cloudflare tunnel in the existing `tauceti`
Cloudflare account. The sections below describe the host, the layout, installation and live updates,
backups, verification, the runtime settings, the cutover and what to watch. Staging builds keep running
on the fleet hosts as today (operator decision, 2026-11-04; measurements in
[staging-runners.md](staging-runners.md)); the service records which runner and host ran each candidate
build and how long each phase took, and makes placement decisions from those measurements later.

## Host requirements

- A fleet host with an ordinary Linux account (the same account as the fleet's workers is fine), systemd
  user services and lingering enabled (`loginctl enable-linger USER`, an administrator step) so the
  service survives logout and reboots. The current host is `chungus2`; lingering is not enabled
  there, so the reboot-startup guarantee remains postponed.
- `git`, `uv`, `python3` (3.11 or newer; `uv` provides the interpreter) and `cloudflared` on the
  account's PATH. The unit's PATH covers `~/.local/bin`, `/run/current-system/sw/bin`,
  `/usr/local/bin`, `/usr/bin` and `/bin`.
- Outbound HTTPS to GitHub and Cloudflare. No inbound port: the tunnel connects outward, and the service
  listens on `127.0.0.1:8780` only.
- Disk for the content clone of `TauCetiProject/TauCeti` (a few GiB), the database (small) and its
  daily backups (14 copies by default).
- The App credentials from the GitHub App section in `~/.config/tauceti-queue/`, mode 0600.

## Layout on the host

| Path | Content |
| --- | --- |
| `~/TauCetiQueue` | the shared clone of `TauCetiProject/TauCetiWorker` that releases are made from; the installers fetch into it and never change its working tree |
| `~/TauCetiQueue-releases/<sha>-<time>/` | one release per install: a detached worktree of the shared clone with its own `.venv`, baked `tauceti_queue/_revision.py` and `.tauceti-queue-release` marker; each installed unit names its own release, and the controller runs `uv run tauceti-queue serve` from its release |
| `~/.config/tauceti-queue/config.toml` | the configuration (below); created from `services/queue/config.toml.example` on first install |
| `~/.config/tauceti-queue/environment` | optional `TAUCETI_QUEUE_*` overrides read by the unit (`EnvironmentFile`); never secrets |
| `~/.config/tauceti-queue/github-app.json`, `github-private-key.pem`, `github-webhook-secret` | the App credentials (GitHub App section) |
| `~/.config/systemd/user/tauceti-queue.service` | the service unit, copied from `services/queue/` by the installer |
| `~/.config/systemd/user/tauceti-queue-backup.{service,timer}` | the daily backup |
| `~/.config/systemd/user/tauceti-queue-clone-maintenance.{service,timer}` | the hourly Git maintenance of the content clone |
| `~/.config/systemd/user/tauceti-queue-repair.service`, `~/.config/tauceti-queue/repair-environment` | the repair worker unit and its environment file (Repair worker below), on the host that runs repair tasks |
| `~/.local/state/tauceti-queue/queue.sqlite3` (+ `-wal`, `-shm`) | the database: approved inputs, batches, claims, CI attempts, pending side effects, settings |
| `~/.local/state/tauceti-queue/backups/` | dated online backups |
| `~/.local/state/tauceti-queue/logs/` | the service's own files (webhook delivery journal); process logs go to journald |
| `~/.local/share/tauceti-queue/content` | the content clone used for chain construction and replay |
| `~/.cloudflared/config.yml`, `~/.cloudflared/<tunnel id>.json` | the tunnel configuration and credentials (Public endpoint) |

## Configuration

`tauceti_queue/config.py` reads defaults, then `~/.config/tauceti-queue/config.toml` (or the file named
by `TAUCETI_QUEUE_CONFIG` / `--config`), then `TAUCETI_QUEUE_<KEY>` environment variables, later layers
winning. Unknown keys are errors. `uv run tauceti-queue check-config` prints every effective value with
its source (`default`, `file`, `env:VARIABLE`, `hostname`) and the problems that would stop `serve`;
`--json` and `--print KEY` serve scripts.

| Key | Default | Meaning |
| --- | --- | --- |
| `repository` | `TauCetiProject/TauCeti` | the opted-in repository |
| `canonical_branch` | empty | the branch the service promotes to; empty means discovered from the repository's default branch at start (`git ls-remote --symref`), never assumed |
| `host` | this machine's host name | the runner placement of the service, reported in status |
| `publication_enabled` | `false` | the cutover flag; `false` is shadow mode (observe, build batches, publish nothing) |
| `content_clone` | `~/.local/share/tauceti-queue/content` | the content clone |
| `database` | `~/.local/state/tauceti-queue/queue.sqlite3` | the SQLite file |
| `credentials_dir` | `~/.config/tauceti-queue` | where the three App credential files live |
| `log_dir` | `~/.local/state/tauceti-queue/logs` | the service's own log files |
| `ci_recovery_report` | `~/.local/state/tauceti-ci-recovery/stuck-heads.json` | the CI recovery pass's stuck-head report, read for status and its alert ([escalation.md](escalation.md), "Stuck PR heads") |
| `listen_host`, `listen_port` | `127.0.0.1`, `8780` | the local listen address the tunnel forwards to |
| `public_url` | `https://queue.taucetiproject.org` | the public base; the webhook address is `<public_url>/webhook/github` |
| `reconcile_interval_seconds` | `30` | the loop's cadence between event-driven wakeups |
| `review_app_id` | `3947238` | identifies legacy automatic publications so policy mode can ignore late output; pre-cutover eligibility mode trusts this App |
| `admission_source` | `policy` | primary policy intake; `eligibility` is only the explicit pre-cutover configuration |
| `admission_lean_root` | `TauCeti` | trusted project root, converted to the allowed Lean path prefix |
| `admission_rubrics` | the ten standard rubrics | required review rubrics, comma separated; trusted service configuration. A rubric the pinned review policy is phasing in (`PHASED_RUBRICS`) is also required, of PRs above its cutoff for their source repository: GitHub and Forgejo number their PRs separately, so each has its own |
| `admission_extra_files` | empty | extra allowed repository paths, comma separated, beyond the configured root file, Lake pins and bibliography |
| `admission_signers` | `@TauCetiProject/reviewers since 2026-12-17T17:00:00Z` | whose GitHub scoreboards count: an `@org/team` (the queue App needs organization Members: read) or a comma-separated login list, either optionally followed by `since <instant>` (ISO-8601 with its offset): a scoreboard last edited before that instant counts whoever posted it. The review Apps always sign. Before the instant a failed listing blocks nothing: every board counts whoever posted it, as it would under any listing, so PRs are approved and join batches as without signers, and `/status` alerts `scoreboard signers ... not listed (approvals proceed until the rule begins ...)` with the cause (`signers.fallback` is true in the poll summary). From the instant on a failed listing leaves PRs pending; once the last listing is an hour old, approved PRs that are still waiting join no batch until the team is listed again, and none is withdrawn, and the alert says every PR waits. When the listing changes, every PR is evaluated again, waiting approvals first, and an approval joins no batch until it has been evaluated under the new listing |
| `forgejo_admission_signers` | `@TauCetiProject/reviewers since 2026-12-17T17:00:00Z` | the same for Forgejo scoreboards, as a Forgejo team (the queue's Forgejo source account must be allowed to list its members, as an owner of the organization or a member of the team, needs no site-administrator rights and is never counted as a signer; its token needs `read:organization`; see [mixed sources](mixed-sources.md)) and with the same optional `since` clause; `forgejo_team_sync --github-team` keeps it equal to the GitHub team |
| `bump_push_logins` | empty | GitHub logins whose Mathlib bump repairs `POST /bump-push` pushes with the App, comma separated; empty turns the route off ([bump-push.md](bump-push.md)) |
| `[settings] insertion_age_window` | `16` | initial runtime control (plan, "Runtime controls") |
| `[settings] repair_concurrency` | `1` | initial runtime control |
| `[settings] stall_interval_seconds` | `900` | initial runtime control |
| `[settings] approval_poll_interval_seconds` | `900` | existing discovery cadence for missed-delivery reconciliation; pending policy work wakes on events or its actual retry deadline |

The `[settings]` values and `publication_enabled` are seeds: `serve` writes a file value into the
store (actor `configuration`) only when the store has no value for the key, or when the stored value is
itself an earlier seed and the file now says something else. A value set through the admin endpoint
(Runtime settings below) records the operator as its actor and is never replaced by the file, so once
the store exists the settings are changed with `settings set`, not by editing the file. Read-only
commands never write settings. Writing a setting's current value journals nothing. `check-config`
reads the store without writing and shows each runtime control's effective value with its source:
the store (and the actor that wrote it, beside the file's value) or the file; status reports the
effective values.

## Install and update

Both are the same command, run on the host as the service account, and both are live: the fleet keeps
admitting workers and CI, nothing is drained, and the only interruption is the service restart.
Normal source discovery recovers missed policy observations. GitHub does not automatically redeliver
failed webhooks; inspect failed deliveries after a restart and redeliver missed operator commands.

```sh
# first time: get the installer; it clones ~/TauCetiQueue when absent
git clone https://github.com/TauCetiProject/TauCetiWorker.git ~/TauCetiQueue
~/TauCetiQueue/services/queue/install.sh                     # origin/main
~/TauCetiQueue/services/queue/install.sh --revision <sha>    # a pinned revision
services/queue/release.sh status                             # what each unit names and runs
services/queue/release.sh safepoint                          # is the controller at a safe point to restart?
```

**One release directory per install.** Each install materialises the requested revision as its own
directory, `~/TauCetiQueue-releases/<sha>-<UTC time>/`: a detached `git worktree` of the shared
clone `~/TauCetiQueue` with its own uv environment and baked revision. The installer then hands off
to that release's copy of itself (so the installer logic is always the target revision's, whichever
copy was started), renders only the units it installs so that every code path in them names the
release, and restarts only those units. Other units keep their own release untouched: nothing
changes under a running process, a crash restarts the same code, and each process reports the
revision it was started from (`/status` for the controller, `revision` in a repair worker's
`worker.json`, the first journal line of the monitoring units). A repair instance gets its own unit
file, `tauceti-queue-repair@NAME.service`, rendered from the template, which takes precedence over
`tauceti-queue-repair@.service`, so installing one worker never changes what another (re)starts
from. A release is built once and never resynced, so its TauCetiTools commit is the one current at
its creation. Data and configuration (`~/TauCetiQueue-data`, `~/.config/tauceti-queue`) stay where
they are.

Releases follow TauCetiTools main on purpose: the shared CI harness and TauCeti's workflows run
Tools main, and the controller's admission and result checks must agree with them. Worker CI does
not: it tests against the TauCetiTools commit in `pyproject.toml`'s `[tool.tauceti-ci] tools-rev`
(`.github/scripts/tools-pin.sh apply`), so a TauCetiTools merge cannot turn the test, build and
macOS jobs red on their own. The `docker` job installs Tools main, as the production image does. `.github/scripts/tools-pin.sh bump`, run from a clean Worker checkout with `gh`
authenticated, opens a pull request that moves the pin to Tools main; its CI runs the Worker suite
against the new commit. Bump after any TauCetiTools change the Worker relies on. A release still
installs Tools main as it is at the time, which can be newer than the pin.

`.github/scripts/tools-pin.sh apply --path DIR` points the dependency at a TauCetiTools checkout
instead of the pin. TauCetiTools' `worker-contract` workflow uses it to run this repository's
`queue_admission` and `queue_admission_adapter` tests against each Tools pull request, because
production runs Tools main as soon as it merges.

`services/queue/release.sh status` lists each queue unit with the revision its unit file names and
the revision its running process runs (marked `*` when the process still runs another directory,
for example after `--no-restart`). After a successful install the installer removes release
directories that no file under `~/.config/systemd/user` names and that no running process uses as
its working directory (background publications included), keeping the newest 5 of those for
rollback (`TAUCETI_QUEUE_RELEASE_KEEP`); `services/queue/release.sh gc` does the same by hand. Only
names of the form `<sha>-<time>` are collected; hand-made worktrees in that directory are left alone.

**The controller, the repair workers and the monitoring units run origin/main HEAD, each from its
own release directory.** Never use systemd drop-ins (`~/.config/systemd/user/tauceti-queue*.service.d/*.conf`)
for queue units: they silently override the installed unit and each other, so the release
directories, `release.sh status` and the installers stop describing what runs. `install.sh`,
`install-repair.sh`, `install-monitoring.sh` ([monitoring.md](monitoring.md)) and `install-security-audit.sh` refuse to run while
one exists for a unit they install. Settings belong in `~/.config/tauceti-queue/environment` (or
`repair-environment*`, `monitoring-environment`) or in the unit files in this repository.

Running any revision other than origin/main HEAD (`--revision`, `--release`, `--checkout` or
`TAUCETI_QUEUE_CHECKOUT`) requires explicit permission from a human operator, and the installers
print a warning when it happens. Whoever does it must rerun the installer with no arguments as soon
as their change lands on main. `/status` reports the running revision, so such a deployment stays
visible.

`services/queue/install.sh` is idempotent. It fetches into the shared clone, refuses a target that
does not descend from the revision the service runs now (rather than forcing it), creates the
release, runs `uv sync` there, bakes the revision into the release's `tauceti_queue/_revision.py`,
writes `config.toml` and `environment` from the examples when absent, runs `check-config`, waits for
a safe point (below), installs `tauceti-queue.service` and the backup service and timer pointing at
the release, `systemctl --user daemon-reload`, enables and restarts `tauceti-queue.service` and the
backup timer, and then verifies the deployment by reading `/status` until the service answers,
comparing the reported `service.revision` with the release and checking that the service's main
process runs from the release. Exit 0 means the running service is the installed release; exit 2 means it answered with a
different revision, from another directory, or not at all, and the next step is `journalctl --user
-u tauceti-queue -n 50`; exit 3 means no safe point came within `--safepoint-timeout`.

**Safe point.** `install.sh` restarts the controller only at a safe point, and waits for one by
default. The wait is about the timing of a restart that takes seconds: admissions, workers and CI
carry on throughout, and nothing is drained or paused. A restart sends SIGTERM; the loop finishes
its current pass, but only for 90 seconds (`DEFAULT_STOP_GRACE`), after which the pass is killed
where it stands. Store writes are transactions and `recover` on start releases the controller's
own claims, so a kill never corrupts the records, but it can cut off a side effect made on GitHub
before it is recorded, or throw away long work. The controller is busy, and the installer waits,
while any of these is in flight:

- a promotion: a pending `promote` outbox entry that is due while publication is enabled. It
  pushes the canonical branch and then records the landing, which reads every member's landed
  commit (about a second each, so minutes for a large batch). Cut off after the push, the landing
  is recorded again on the next start, and with mixed sources the unsettled send is
  `landing-uncertain` until reconciled.
- a CI dispatch: an attempt in `dispatch_state` `sending` sent in the last 5 minutes. Cut off
  before GitHub's acknowledgement is recorded, its outcome stays unknown: the head waits until the
  run is discovered or, with none, the dispatch timeout (`dispatch_timeout_seconds`, 600, longer while
  GitHub creates runs late) turns it into an infrastructure
  outcome that is retried, delaying the head's CI by about ten minutes.
- a controller replay: an unexpired, unreleased claim of worker `controller`, held while an
  insertion probe or a head rebase replays a chain. A restart releases it (`released` in the
  `restart` journal entry) and the replay starts again.

These are not busy, and the check only reports them: the head's repair-worker claims and open task
(a restart keeps worker claims, and workers retry renewals every 15 seconds and a result for
minutes), a head CI run executing on GitHub (its run id is recorded and the controller re-reads it by
polling, so a missed webhook costs at most `polling_interval_seconds`), and pending outbox entries
(persisted and resumed). A dispatch still `sending` after 5 minutes was left by an earlier
interruption; a restart does not make it worse, so it is reported as stale and does not block.

The check reads records, not the running process, so it lowers the odds of cutting work off rather
than ruling it out. The pass running when SIGTERM arrives finishes, and can start new work after
the check. Some work leaves no record to see: replays that take no controller claim (pre-rebase,
sealing from a pre-rebase or a clean prefix, main-integration removal), a landing found by
observing the canonical branch rather than by a promotion, and the main-integration and Forgejo
PR-build dispatches (cut off, these cost a duplicate CI run at worst). A controller claim leaked by
an unexpected exception reads as busy until it expires (`claim_ttl_seconds`, 900 by default).

`services/queue/release.sh safepoint [--database FILE]` runs the same check
(`services/queue/safepoint.py`, which reads the database read-only in one snapshot, default
`~/TauCetiQueue-data/queue.sqlite3`) and prints a `busy:` line per operation and `info:` lines for
the rest; it exits 0 at a safe point, 1 when busy and 2 when it cannot read the database. The
installer runs it every 5 seconds on the database `check-config` names, after building the release
and before changing any unit, and restarts within seconds of a safe point. While the controller
runs, a missing database or one without the queue's tables counts as unreadable, so as busy. It prints the state
whenever what is busy changes. Busy states last seconds, so a wait is normally short; after
`--safepoint-timeout SECONDS` (default 1800; 0 waits as long as it takes) it exits 3 with the units
and the running service unchanged. `--no-safepoint` restarts at once, for a controller wedged in a
busy state (the restart is still crash-safe); `--no-restart` restarts nothing and so waits for
nothing; with the service not running there is nothing to wait for. Like `--when-idle`, the flags
are parsed by the copy of the installer you start, so an older copy stops with `unknown argument`.

**Rollback** points a unit back at a previous release directory and restarts only it, without
rebuilding anything: list the candidates with `ls ~/TauCetiQueue-releases` (or `release.sh status`
for the ones in use), then run the matching installer with `--release`, for example
`~/TauCetiQueue/services/queue/install.sh --release ~/TauCetiQueue-releases/<sha>-<time>` or
`install-repair.sh --instance 2 --release ...`. It warns like `--revision`, runs that release's own
installer and verifies as usual. The installers refuse to move a unit backwards with `--revision`;
`--release` is the explicit way.

**Migration from the shared checkout.** Before this layout every unit ran from `~/TauCetiQueue`
itself. The first install with the new installers works from that layout live, one unit at a time,
with no drain: start the release-aware installer from a fresh clone so that `~/TauCetiQueue`'s
working tree, which the not yet migrated units still run, is not changed:

```sh
git clone -q https://github.com/TauCetiProject/TauCetiWorker.git /tmp/tcq-bootstrap
~/TauCetiQueue/services/queue/backup.sh               # as before any controller install
/tmp/tcq-bootstrap/services/queue/install.sh
/tmp/tcq-bootstrap/services/queue/install-repair.sh --when-idle    # each once it is between tasks
/tmp/tcq-bootstrap/services/queue/install-repair.sh --instance 2 --when-idle
/tmp/tcq-bootstrap/services/queue/install-repair.sh --instance 3 --when-idle
/tmp/tcq-bootstrap/services/queue/install-monitoring.sh
/tmp/tcq-bootstrap/services/queue/install-repair-cleanup.sh --database ... --clone ... --root ...   # the arguments in "Terminal repair worktree cleanup"
/tmp/tcq-bootstrap/services/queue/release.sh status
```

Each command moves only its own units to a new release; the others keep running from
`~/TauCetiQueue` until their turn. When `release.sh status` shows no queue unit left on
`~/TauCetiQueue`, fast-forward it once (`git -C ~/TauCetiQueue merge --ff-only origin/main`) so that
its scripts are the release-aware ones; from then on any copy can start an install, because it hands
off to the target release's installer. The old `tauceti-queue-repair@.service` template stays
installed and still names `~/TauCetiQueue`, but no instance with its own unit file uses it. Other
host units outside this repository that use `~/TauCetiQueue/.venv` keep working; that environment
is no longer updated by the installers. Until that fast-forward, a migrated unit can be moved back
to the shared checkout, which still holds the old code and environment: install the old unit file
(`git -C ~/TauCetiQueue show HEAD:services/queue/<unit>`) into `~/.config/systemd/user/`, remove an
instance's own `tauceti-queue-repair@NAME.service`, `daemon-reload` and restart that unit. After it,
roll back with `--release` instead.

`--no-restart` installs without restarting (the running service keeps its revision; verification then
reports the mismatch deliberately). The unit has `Restart=always`, `TimeoutStopSec=120` and
`KillSignal=SIGTERM`: on stop the process finishes its current reconciliation step, stops the HTTP
server and closes the store before exiting, so a restart never interrupts a store write.

The current deployment uses systemd user units despite lacking lingering: process recovery works
while the user manager runs, but reboot startup is not guaranteed. Follow the
[current deployment procedure](#supervision-and-deployment); retired detached launchers must not run
alongside the units.

Useful commands:

```sh
systemctl --user status tauceti-queue
journalctl --user -u tauceti-queue -f
uv run tauceti-queue status                     # one-screen summary from the local port
uv run tauceti-queue status --json | jq .service
uv run tauceti-queue status --url https://queue.taucetiproject.org   # through the tunnel
```

While the head's CI run is in progress, `status` also reads that run's live build report from the
public CI operations snapshot (`https://ci-data.taucetiproject.org`, no GitHub calls) and prints a
line such as `build: phase build, 44,180 jobs done, ~54% of ~81.8k jobs (from last PR build), 905/min,
ETA ~19 Nov 20:10 AEDT`. Lake's own total grows as it discovers jobs, so the percentage and ETA use
the receiver's estimate, the latest finished build's final job count; without one only the done count
and rate are shown.
TauCetiTools' build reporter, outside the bwrap sandbox, posts these counters every fifteen seconds;
they come from candidate output, so they are observations only. When the report is unavailable the
head shows its running step alone (`tauceti_queue/build_progress.py`).

## Current deployment

The controller, SQLite store, content clone, public tunnel, monitoring publisher,
history timer and backup timer run as `kim` on **tauchonki2** since November 10.
The public hostnames `queue.taucetiproject.org`, `bors.taucetiproject.org` (the queue's old name,
kept for the tools that read its feeds) and `gerat.taucetiproject.org` (its new name, added 30 Nov:
a `cloudflared tunnel route dns` CNAME and an ingress entry in `~/.config/tauceti-queue/tunnel/config.yml`,
whose previous version is `config.yml.before-gerat-20261130`) all terminate at the existing tunnel
identity on that host and serve the same routes. Opening either hostname's root (or
`/repositories/1`) shows a page saying Bors is retired and the queue is now called gerat, with links
to the live queue at `https://taucetiproject.org/ci/#queue` and the per-PR page
`https://ci-data.taucetiproject.org/queue/pr/<number>`; a Bors-style `/batches/<id>` link redirects to that batch's
live view. The feeds keep their JSON byte for byte and add only a `Link: ...; rel="help"` header. Canonical `main`, publication,
automatic admission and the persisted three-worker concurrency policy are unchanged.

Repair workers transfer individually at fresh idle heartbeats with no live claims.
During the transition, existing claims continue on chungus2 and renew against the
same public queue URL; replacement workers use `@tauchonki2` identities. A finite
handoff service on chungus2 stops each old worker only when idle, starts its
counterpart on tauchonki2, mirrors retained task observations, and collects source
worktrees against a fresh read-only snapshot of the destination database. Never
restart a retired source worker to repair apparent inactivity without checking
current claims and the handoff receipt first.

New staging builds are pinned by repository variable `STAGING_RUNS_ON` to
`fleet-74773fc7f54d4877add11d80113fe340`, tauchonki2's reserved staging-only runner.
Its CPU weight is 10000 versus 100 for ordinary PR runners. Staging compiler
memory-admission sleeps are disabled; ordinary CI retains its admission policy.
Physical VM/cgroup limits still apply. Already-running staging builds finish on
their original host; neither routing changes nor controller relocation moves them.

The November 10 cutover stopped the old writer and tunnel, transferred a consistent
SQLite backup with verified integrity and table counts, synchronized final source
refs and publisher state, and verified local health before enabling the destination
tunnel. Public service returned after approximately 40 seconds. Active staging and
repair processes retained their run identities. The source controller, tunnel,
monitoring and backup units are disabled and masked to prevent competing writers
or stale publication. The App delivery journal covered the cutover window: all eight
relevant missed deliveries were confirmed successful; 1,417 failed notifications
were discarded by the existing primary-intake filter. Migration evidence and final source snapshot are under
`~/TauCetiQueue-data/migration-tauchonki2-20261110/` on chungus2; the destination
holds its runtime checks and transfer receipts under the same path.

All active processes use systemd user units. There are no detached controller/tunnel supervisors
on the destination. The retired units on chungus are masked and its `run-service.sh`,
`run-tunnel.sh`, `restart-service.sh` and deployment helpers refuse execution. Original files,
final database backup and migration evidence remain under
`~/TauCetiQueue-data/controller-migration-to-chungus2-20261108/` on chungus. Older repair worktrees
and agent logs remain there as history; task JSON needed for reporting was copied to chungus2.
Do not resurrect any retired unit while the new controller is authoritative.

Tauchonki2 has `Linger=yes`; the enabled user units and timers start with its user manager
after reboot. Verify the public endpoint, backup, monitoring and worker claims after recovery.

Production repair admission uses `repair_concurrency=3` and `background_start_limit=2`.
Count all live claims when starting a task: a non-head task can increase the total to
at most two, while a head task can increase it to three. Keep head priority and one
owner per batch. Two non-head preparations can therefore run while no head needs
repair, with a worker available when a head task appears. Claims are still pulled by
idle workers on their polling intervals; this rule removes the wait for another
repair to finish.

Run three interchangeable processes with distinct identities and task roots. The
additional user unit is `tauceti-queue-repair@3.service`, using the private
`repair-environment-3` and `~/TauCetiQueue-data/repair-3`. Add that root to both repair
worktree cleanup and public monitoring (and historical telemetry) when enabling it.
Existing active workers need not restart for controller admission changes.

Paths on tauchonki2, where they differ from the default layout:

| Path | Content |
| --- | --- |
| `~/TauCetiQueue` | shared clone that releases are made from |
| `~/TauCetiQueue-releases/<sha>-<time>/` | one release per install; each queue unit names its own (`services/queue/release.sh status`) |
| `~/.config/tauceti-queue/config.toml` | `host = "tauchonki2"`, existing App/review/admission configuration and data paths |
| `~/.config/tauceti-queue/environment` | controller overrides, including `SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt` for NixOS TLS trust |
| `~/TauCetiQueue-data/clone` | controller content clone, including retained private source refs |
| `~/TauCetiQueue-data/queue.sqlite3` (+ `-wal`, `-shm`) | authoritative queue database |
| `~/TauCetiQueue-data/logs` | service-owned files; process logs use `journalctl --user -u tauceti-queue` |
| `~/TauCetiQueue-data/repair-clone`, `repair`, `repair-2`, `repair-3` | separate repair Git clone and worker task/cache roots; active tasks use private writable dependencies |
| `~/TauCetiQueue-data/repair-shared/lake-cache` | one shared Lake cache for all repair workers, seeded from the source host |
| `~/TauCetiQueue-data/monitoring/` | publisher identity/epoch/delta state, private token, prepared observations and pinned exporter release |
| `~/TauCetiQueue-data/reports/` | retained pilot inputs and Bors baseline used by the history timer |
| `~/.local/state/tauceti-queue/backups/` | daily and pre-deployment SQLite backups; an immediate destination backup was verified |
| `~/.config/tauceti-queue/tunnel/config.yml`, `<tunnel id>.json` | existing tunnel identity and configuration; DNS did not change |
| `~/TauCetiQueue-data/migration-tauchonki2-20261110/` | cutover checks, runtime setup and worker-handoff evidence |

### Supervision and deployment

On tauchonki2:

```sh
systemctl --user status tauceti-queue cloudflared-tauceti-queue
systemctl --user status tauceti-queue-repair tauceti-queue-repair@2 tauceti-queue-repair@3
systemctl --user status tauceti-queue-monitoring
systemctl --user list-timers 'tauceti-queue*'
```

The controller and repair units use `LimitNOFILE=65536`. Their process supervisors remain outside
worker OOM victim groups. Monitoring/history units retain their previous limits and run independently
of scheduling. The publisher reads local worker roots directly. During the November 10 transition,
retained source observations are mirrored under `legacy-chungus2/`; remote PID liveness
is unverified. The finite handoff service refreshes those observations until each old worker stops.

Before an update, take an online backup with `services/queue/backup.sh` and verify the target
revision. Use the service installer for controller deployment; it creates the controller's own
release and restarts only `tauceti-queue.service`. The repair workers and monitoring keep their
releases until their own installers run, so an update that changes repair code needs
`install-repair.sh` for each worker (and `release.sh status` shows which units still run older
code); a running task is abandoned and its claim released, so install a worker right after
`worker.json` reports `idle` to avoid losing its task. Keep ordinary admissions enabled. Verify public revision, accepted
members, claims, CI identity and useful progress after the update; do not use the retired shell
helpers on chungus.

Never edit or `git pull` inside a release directory: units may run from it, and its baked
revision would stop describing the code. A manual `systemctl --user restart` of a unit restarts the
same release.

Stop a service through its unit rather than killing arbitrary process patterns. On a host without
lingering, the units/timers may need starting after a reboot/user-manager restart. Confirm public
health and backup/monitoring freshness afterward. Never run two controller writers or two publishers
for the same database/source identity.

### Hosts without lingering

Without lingering, units provide normal crash/OOM recovery only while the user manager runs.
After reboot or manager loss, start the units and timers and verify endpoint and observation
freshness. Keep repair supervisors outside the worker cgroups: `nohup` does not prevent a login
scope OOM kill from taking a worker and its restart loop together.

GitHub user API quota is shared with other operator tooling and repair identity checks; keep
operator polling sparse so it does not stall worker claims.

### Controller relocation on November 8

Preparation copied the code at the running revision, App/tunnel credentials, Git clone and pinned
monitoring release. Configuration, Python TLS trust, App authentication and tunnel rules were
verified before the outage. The old controller stopped gracefully; a final SQLite backup passed
integrity checking. Every table count, active batch/base/tip/version and retained Git object was
verified before starting the destination. All 4,363 existing member records and effective runtime
settings matched afterward. Repair workers retained their processes and identities.

The public endpoint was available on chungus2 approximately 73 seconds after cutoff. The tunnel
UUID stayed `be28d750-6092-4526-8aed-76a0d0bf7c66`; its old connector stopped before the destination
connector started. Monitoring transferred its persisted source/epoch state, and backups were
started and verified on the destination. GitHub's App delivery journal was audited across the
outage: all 159 failed deliveries were recovered with the App's redelivery API and matched to
successful delivery GUIDs. Polling alone does not recover every comment/review event. Preserve the recovery receipts with migration
state; ambiguous POST responses require read reconciliation, not blind retries.

Head 388 was already held on an import-header CI preflight failure before relocation. Preserving
that head is not evidence of a fresh green build or landing, and the relocation did not change
its verdict or retry policy. New controller journal/admission activity and fresh local worker
observations establish continued operation; the existing CI failure requires separate diagnosis.

### Future relocation or rollback

A future host move follows the same ownership transfer: prepare tools, credentials, code, TLS,
content objects and monitoring release first; then stop the source writer and publisher, take a
consistent final database backup, and copy it with the final Git refs and publisher state. Validate
members/settings and source objects before starting the new controller. Switch the existing tunnel
only after local health is verified. Audit/redeliver outage webhooks, run a destination backup and
verify monitoring/history and worker claims.

Rollback to the previous host requires transferring the **current** tauchonki2 database and source/publisher
state after stopping its authoritative services. The old pre-move backup is historical, not a safe
replacement for work accepted since cutover. Restore/unmask the source units and configuration only
once destination ownership has ended. Retained credentials and originals make rollback possible;
old data is kept until an operator authorizes cleanup.

## Repair worker

When a head's CI fails with attributable diagnostics the service creates a repair task (or a
rebase-conflict task when a canonical advance conflicts); nothing happens to it until a worker claims
it. `tauceti_queue/repair_task.py` ([repair-task.md](repair-task.md)) is that worker, and
`services/queue/tauceti-queue-repair.service` runs it continuously as a systemd user unit: retry
pending deliveries, claim, prepare warm artifacts, run the repair agent, push the chain to the task's
submission ref, submit it, report the provider outcome to `/tasks/inference` (the inference hold),
sleep the poll interval when nothing is claimable. A task's failure, a service outage or a refused
authorization is logged and retried on the next pass; the loop never exits for them. The worker's
admin check is cached for six hours in `admin-check.json` under the task root, and when GitHub cannot
answer it (rate limit, 5xx, network) the worker keeps the cached answer or, with none, claims anyway
and relies on the service's own admin enforcement; only the API saying the account is not an admin
stops it, and `--check` reports the cached verification's age. The worker runs
on the service host today; it only needs the service URL, so it can run on any host meeting the
requirements below (the service's `repair_concurrency` setting bounds how many hold a task at once).

Repairs take the CPU before the CI and staging VMs that share their host, and yield the disk to
them. Every repair unit runs in
`tauceti-repair.slice` (installed by `install-repair.sh` beside TauCetiFleet's `tauceti-fleet.slice`
under `tauceti.slice`, with `CPUWeight=1000` and `IOWeight=10` against the fleet slice's 100), at
`Nice=10` with the lowest best-effort IO priority (not the idle class, which could stall the claim
lease's renewal); every thread and child inherits these, bwrap sandboxes and the agent's processes
included, and the background publisher's transient unit is started in the same slice with the same
settings. The slice weight is what counts against the VMs: the cgroup CPU controller shares a busy
host between sibling slices by weight, so a reniced process in `app.slice` competes as `app.slice`
does, and the VMs' own weights (staging 10000, infra 1000) rank them only inside the fleet slice.
At 1000 against 100 the repairs get about ten elevenths of `tauceti.slice`'s CPU when both want
more than it has, and the VMs the rest (the small queue-control and pr-status VMs share that
eleventh by their weights, far below staging's);
the weights are work-conserving, so neither side ever stops. The head batch's prepare is the
queue's critical path and staging has hours of slack behind it, so the prepare comes first
(decisions/ref-563). Until 25 Dec 2026 the slice ran at `CPUWeight=10`, about a tenth of the VMs.
Inside the slice the head batch's work comes first: the repair units set no CPU weight of their own, so
the slice enables no CPU controller for them and all repair processes share its CPU by niceness, and
during a background task (`prepare` or `pre_rebase`, work for a later batch) every sandboxed build,
the agent's included, runs at niceness 19 (`repair_sandbox.prioritized`). Giving a repair unit a CPU
weight would make each unit a separate CPU group and end this ordering.
Disk traffic is ordered only where the block layer honours cgroup weights or IO priorities (BFQ,
mq-deadline, or io.cost configured for the device); tauchonki2's devices use `none`, so there
nothing orders it. Memory goes to the staging VM first (decision 111). TauCetiFleet puts one hard ceiling on
`tauceti.slice`, over its VMs and the repair slice together, and sets the repair slice's `memory.high`
live to repair's use plus the free memory under that ceiling, minus about 20 GiB; the slice unit sets
no memory limit of its own. As the staging VM grows, the kernel reclaims, swaps and slows repairs
(VM memory cannot be swapped), and the repair builds' compiler wrapper, which measures the same
ceiling, stops starting compilers. The repair units run at `OOMScoreAdjust=1000` (the background
publisher too), so an OOM kill takes a repair process rather than a VM, and the worker restarts. The
kernel adds adjustment/1000 of the OOM domain's RAM and swap to each process's memory, so this holds
while no VM (at 200) holds over 80% of that; on tauchonki2, with 62 GiB of swap, no VM under the
112 GiB ceiling can. If repairs
slow down, read the slice's `memory.pressure`, `memory.events` (`high`) and swap activity: that is the
intended priority while a staging build needs the memory. A `renice` by hand affects only the thread it names, not the other threads of a
multithreaded process such as `lake` or the worker, nor their later children.

Queue repair sessions using Claude (subscription or API) give Bash EOF on its default stdin.
The worker atomically writes `bash-env.sh` beside its persistent private Claude config and selects
it with the CLI's session `--settings` override. This intentionally overrides inherited, user and
project `CLAUDE_ENV_FILE` settings for these repair sessions, without editing those settings files.
Explicit input redirections, pipelines and heredocs still supply input normally. This works around
[Claude's compound-command stdin bug](https://github.com/anthropics/claude-code/issues/84424), where
a diagnostic filter without a filename could otherwise wait until the shell timeout. Codex and
other worker sessions keep their existing configuration. To run the native regression without
inference or credentials, use `TAUCETI_TEST_CLAUDE=claude uv run python tests/queue_claude_stdin.py`;
it drives the production repair launcher against a scripted local API, including cwd changes,
conflicting settings and a resumed session.

The service resolves each worker's bearer token through `GET /user`, which spends the token owner's
user quota, shared with any other tooling on that account. What GitHub answered is kept in the
store's `identity_cache` table (the SHA-256 fingerprint of the token, never the token, with the login
and the time GitHub last confirmed it; likewise each login's repository-admin answer) and loaded at
start, so a restart while that quota is exhausted does not lock the workers out. An answer is
revalidated in the background every five minutes once it is six hours old; while GitHub is rate
limited or unavailable the stored answer is served (logged once per token per hour) and lookups of
known identities pause until the limit's reset. A stored answer expires when GitHub has not
confirmed it for seven days, when GitHub answers that the token is invalid, or when an admin revokes
it with `POST /admin/revoke-identity` `{"login": "<login>"}` (bearer token of a repository admin),
which forgets that login's tokens and admin answers. Only a token the service has never resolved is
refused (401) during an outage. `/status` reports `identities`: `cached` (bearer identities),
`admin_answers_cached`, `github_lookups_rate_limited`, `github_lookups_retry_at` and
`last_lookup_error`. On the worker side a 401 or 5xx answer to a claim renewal does not abandon the
task: the agent keeps running and the renewal is retried until the claim's expiry, and a renewal that
succeeds before then continues the claim.

### Host requirements

- The account's systemd user services with lingering enabled, `git`, `uv` and `gh` on the unit's PATH
  (`~/.local/bin`, `~/.elan/bin`, `~/.nix-profile/bin`, `/run/current-system/sw/bin`, `/usr/local/bin`,
  `/usr/bin`, `/bin`), and outbound HTTPS to GitHub, the Lake artifact cache service and the inference
  provider.
- **Disk.** The task root holds a private Lake artifact pool (every build's outputs are stored there,
  about 13 GB per build of a large candidate; the experiments needed tens of GB per base and were
  stopped by a full disk), one worktree per running task (a full checkout plus its `.lake/build`) and
  the extracted Mathlib (7.7 GB per task unless `TAUCETI_QUEUE_SEED_PACKAGES` shares one). Budget
  50 GB free and prune the pool between bases with
  `uv run python -m tauceti_queue.repair_experiment prune --root <task root>`; the worker's `--check`
  fails below 20 GiB free.
- **Toolchain.** `elan` with the toolchain the content repository pins (`lean-toolchain`, installed on
  first use by the `lake` shim at `~/.elan/bin/lake`), and the fleet's Lake artifact cache reachable
  (`lake cache get --service tauceti-public`). The worker never builds Mathlib: it restores the base's
  outputs from the cache and builds the batch's own modules.
- **Build sandbox.** `bwrap` (bubblewrap) on PATH with unprivileged user namespaces: every `lake
  build` the worker runs is confined the way CI's required build is ([repair-task.md](repair-task.md),
  "Sandboxed builds"), and `--check` runs `true` inside the sandbox. On NixOS it is
  `/run/current-system/sw/bin/bwrap`. A host without it may set `TAUCETI_QUEUE_SANDBOX=0` in the
  environment file, which runs builds unsandboxed and says so in the log on every build.
- **Credentials**, by name; never print their values.
  - On the queue service's host, the queue App: `TAUCETI_QUEUE_GITHUB_APP` names the directory holding
    `github-app.json` and `github-private-key.pem` (the service's own `~/.config/tauceti-queue`). The
    worker mints installation tokens itself, narrowed to contents write, workflows write and metadata
    read, kept in memory and renewed five minutes before they expire; it exports the current one as
    `GH_TOKEN` for its own `gh` calls and for the submission push through `gh auth git-credential`,
    and points its `gh` at an empty config so the host's gh login is never read. Its git reads a
    private global config that includes `~/.gitconfig` and then resets every GitHub credential helper
    and `http.extraHeader`, leaving `gh auth git-credential` alone, so no personal helper answers a
    fetch or push and no storing helper keeps the token. Its local check
    before claiming is that the installation reads the repository with contents write. To the service
    it presents `github_app.local_worker_bearer`: a timestamp and an HMAC keyed by the App's private
    key, minted per request and accepted for five minutes. The service verifies it with its own copy
    of the key, with no GitHub request, and resolves it to the App's bot login (`tauceti-queue[bot]`),
    which may claim, renew, release, checkpoint, submit and report inference; every `/admin/` route
    refuses it, and no GitHub token can resolve to that login. Trust: any process that can read the
    App's private key can now act as a repair worker. Such a process can already mint installation
    tokens that push to the content repository and act as the queue itself, so this adds no new
    holder of power; the bearer does not expose the key, and a captured one is a worker credential
    for at most five minutes. Rotating the App key revokes it.
  - Elsewhere, the GitHub token of the worker's dedicated account, which must be a repository admin on
    `TauCetiProject/TauCeti`: the service applies `security_audit.require_admin` to the login the
    bearer token resolves to at claim and at submit, and the worker applies the same predicate before
    claiming. It is read from `TAUCETI_QUEUE_TOKEN_FILE` (a mode 0600 file), else
    `TAUCETI_QUEUE_TOKEN`; without either the worker refuses to start. It never falls back to
    `GH_TOKEN`, `GITHUB_TOKEN` or `gh auth token`: on a shared host those are an operator's personal
    token, whose hourly quota every agent on that account shares. Use an account other than the
    operator's (a second token of the same user shares the same quota). The worker exports the token
    as `GH_TOKEN` for its own `gh` calls, so its admin checks and the git push of the submission ref
    (through `gh auth setup-git`'s helper) use the same account; agents never inherit it. Make
    `gh auth git-credential` the only GitHub credential helper (as `gh auth setup-git` writes it),
    so no stored personal token answers the push first.
  - One credential per provider in the chain `TAUCETI_QUEUE_PROVIDERS` (default `claude,codex,api`;
    [repair-task.md](repair-task.md), "Providers"). `claude`: Claude Code's credentials in
    `$CLAUDE_CONFIG_DIR/.credentials.json` (default `~/.claude`), copied into the task's isolated config
    dir with `ANTHROPIC_API_KEY` unset so the subscription is billed, as in the experiments; `claude` on
    PATH. `codex`: the Codex credential in `$CODEX_HOME/auth.json` (default `~/.codex`, written by
    `codex login`), copied into the task's isolated `CODEX_HOME` as the fleet seeds its isolated
    workers'; `codex` on PATH. `api`: `ANTHROPIC_API_KEY` in the environment file itself (mode 0600),
    which the worker takes out of its own environment at start and gives only to that provider's agent.
    The `claude` binary first on PATH must be recent enough for the configured model; the managed
    install must come before any older copy on PATH. Likewise check
    `codex --version` against another fleet host's: an outdated Codex CLI rejects the default model
    (below).
    Leave a provider out of the chain when the host has no credential for it; `--check` reports each
    one named in the chain.
- **Worker cache** (optional): `TAUCETI_REPAIR_CACHE_URL`, `TAUCETI_REPAIR_CACHE_UPLOAD_URL` and
  `TAUCETI_REPAIR_CACHE_KEY_FILE` ([repair-task.md](repair-task.md), "Repair cache publication").
  The bucket and `repair-cache.taucetiproject.org` are configured on chungus2, including a private
  upload credential; publication uses the existing worker configuration.
- **Parallel agents.** `TAUCETI_QUEUE_PARALLEL_AGENTS` (default 3) bounds the concurrent agents within
  one task ([repair-task.md](repair-task.md), "Parallel agents within one task").
- **Lookahead helpers.** `TAUCETI_QUEUE_LOOKAHEAD_HELPERS` (default 16, half for background work; 0 turns it off) is the number of
  helper agents resolving a rebase task's later conflicts on its target while the replay works on the
  current one (`tauceti_queue/repair_lookahead.py`). Each helper builds in its own worktree.
  `TAUCETI_REPAIR_LEAN_JOB_BUDGET` (default 24; 0 for none) bounds the Lean jobs of the serial
  build and the helpers' builds together: the serial build keeps `TAUCETI_REPAIR_LEAN_JOBS` and the
  helpers share the rest, which caps both their number and each one's jobs (by default 8 helpers at
  1 job each; decisions 219 and 231).
- **Host-wide Lean job budget.** The next head's pre-rebased preparation builds at up to
  `critical_lean_jobs` (32) Lean jobs while the other workers' builds narrow to their share of
  `repair_lean_job_budget` (48), with memory watched (decision 330, option A; [repair-task.md](repair-task.md),
  "Host-wide Lean job budget"). Turn it off without a deploy with
  `uv run tauceti-queue settings set critical_lean_jobs 0`: the next renewal (within 15 s for a
  preparation) plus the worker's next 10 s memory check lowers a running boosted build's limit to
  16, its extra compilers finish their current modules, and every later build stays at 16. The workers'
  leases, the boosted build's slot `limit` and any memory fallback (`fallback.json`, with its reason and
  `until`) are in `~/TauCetiQueue-data/lean-jobs/`; deleting `fallback.json` ends a fallback early. The
  worker journals log `[lean-budget]` lines: a critical preparation that builds at 16 and why, a
  fallback and its reason, and each task's grants with the lowest memory available and the highest
  memory pressure its watch saw.
  Each worker takes its lease when it starts, and a boost starts only once both other repair workers
  hold leases there, so a live rollout needs no ordering: until all three units run the budget's
  code, every build stays at 16.
- The content clone named by `TAUCETI_QUEUE_CLONE` (the installer creates it).

### Terminal repair worktree cleanup

On the colocated controller/repair host, install the lifecycle collector after deploying the
worker/publisher ownership leases:

```sh
~/TauCetiQueue/services/queue/install-repair-cleanup.sh \
  --database ~/TauCetiQueue-data/queue.sqlite3 \
  --clone ~/TauCetiQueue-data/repair-clone \
  --root ~/TauCetiQueue-data/repair \
  --root ~/TauCetiQueue-data/repair-2 \
  --root ~/TauCetiQueue-data/repair-3
```

`tauceti-queue-repair-cleanup.timer` runs independently of the workers, on startup and every minute
after the preceding collection ends. It reads the local authoritative SQLite database without
writing it. Landed/removed batches and submitted/superseded tasks are eligible, including worktrees
left by failed attempts and `task-<id>-group-*` parallel worktrees. A parked batch tree
(`worktrees/batch-<id>`, about 30 GiB with its `.lake`) is removed once its batch has landed or been
removed; its identity comes from the task recorded in the tree's `.lake/tauceti-batch-tree.json`, and a
tree without a known task is kept and reported as `unknown`. The collector removes their Git
worktree registrations and build/dependency directories; task JSON, logs, retained refs and artifact
caches remain. `--keep-worktree` does not exempt terminal work from this collector.

Each worker attempt and background publisher holds a shared per-task filesystem lease. Collection
requires the exclusive lease and rechecks lifecycle, checkpoint identity and live claims before
removing anything. It defers active owners and live claims, allows a bounded two-minute publisher
startup handoff, and retries deferred trees on subsequent runs. A killed owner releases its kernel
lock automatically; stale publisher records cannot retain trees indefinitely. Lease files live
outside the trees and are never unlinked. Unknown/mismatched task identity, unreadable state and
symlinked roots are not deletion authority. Do not point a collector at a different queue's database.

```sh
# Preview eligible/busy trees (no worktrees removed):
.venv/bin/python -m tauceti_queue.repair_cleanup \
  --config ~/.config/tauceti-queue/repair-cleanup.json
systemctl --user status tauceti-queue-repair-cleanup.timer
journalctl --user -u tauceti-queue-repair-cleanup -n 20
```

Errors fail the oneshot and remain visible in its journal; the timer retries on the next pass.
This requires the database and worker roots on the same host. Remote-worker lifecycle collection
needs an authoritative remote protocol rather than inferring terminality from missing status rows.
The collector does not bound the separate artifact cache or implement a disk-space admission gate.

### Repair execution on chungus2

The November 7 move changed only repair execution. The two idle source workers were stopped and
disabled, with no unfinished checkpoint or active claim to transfer; old worktrees, outcomes and
logs remain on chungus. The replacement workers run revision `6348a0116c2c` from `~/TauCetiQueue`
on chungus2 and use its own GitHub administrator login and subscription credentials. The existing
API-provider and repair-cache upload configuration were copied privately, without changing
provider order, pacing, queue concurrency, admission or Fleet settings. The unit environment sets
`SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt` for Python's TLS verification on this NixOS host.

Live state on chungus2 is under `~/TauCetiQueue-data/repair{,-2,-3}`, with the common content clone at
`repair-clone`. To avoid duplicating old caches on a nearly full filesystem, the two private cache
directories were initially seeded with hardlinks from one fresh public-main fetch. Dependency
sources and built outputs at `mathlib-packages` were hardlinked from a compatible local checkout;
every package revision was checked against the current manifest, including Mathlib
`1b1ccf4b088b32fa3f23f2de1127433254a81e1e`. That initial read-only seed configuration was retired on
November 8: stock Lake attempts to update artifact permissions/hash metadata even while replaying
existing dependency outputs, which fails inside the sandbox
(`failed to cache artifact: read-only file system`). All three environments now leave
`TAUCETI_QUEUE_SEED_PACKAGES` empty and use the normal private dependency preparation path.
Do not restore the shared read-only symlink without validating a real `lake build`, including
artifact-cache replay. A direct Lean compilation alone does not test this path.

The failed task-56 worktree on worker 2 received an independent XFS reflink copy of its dependencies;
a stock-Lake sandbox build of `Batteries.CodeAction.Deprecated` passed afterward. The task was
reclaimed by worker 1 with normal private dependency preparation, and its streaming build produced
successful TauCeti compilations without the read-only artifact error. The dependency seed and
original environment files remain retained for diagnosis. Builds keep stock Lean `v4.36.0-rc2`,
the offline sandbox, Lake artifact caching and the existing pressure gate. Check disk before large
repairs and retain the existing cache-pruning discipline; private dependencies consume additional
space.

The temporary SSH observation mirror used between the November 7 repair move and the November 8
controller move is now retired. The local monitoring publisher reads `repair`, `repair-2` and `repair-3`
directly on chungus2, including original worker PIDs, task progress and build-log observations.
Historical task/outcome JSON was copied from chungus; larger old transcripts and worktrees remain
retained there. The masked repair units and archived launchers on chungus are not a second active
execution path. A repair-only rollback must preserve any new claimed work and explicitly restore
its source state; a controller rollback must transfer the current database as described above.

The chain is tried in order for each task. A subscription provider is eligible only while the fleet
pacer (`tauceti_worker.quota`, the same usage endpoints and `time%:budget%` curve the worker's `--pace`
flag applies) reports it under pace; `TAUCETI_QUEUE_RATE` sets that curve for the repair worker (unset:
the pacer's default, `60:40`). A subscription over its pace or unmeasurable (no credential, a usage
endpoint failure) is skipped with the reason in the journal; a provider that fails to start or answers a
rate-limit or authentication error before doing any work hands the task to the next one at once. Each
task's outcome and `worker.json` (`providers` counts, `last_outcome.provider_attempts`) record every
provider tried or skipped with its reason and seconds. `--providers` and `--rate` override the two
settings on the command line.

The intended production provider for the three repair workers is `api`; the subscriptions rank above it
only for testing and may stay logged out. Their skip lines for a missing or expired credential (such as
`provider claude skipped: no claude accessToken` or `provider codex skipped: codex token expired; refresh
left to the operator`) are expected:
do not report, file or log in again over them unless Kim asks ([Providers](repair-task.md#providers)).

Codex through a ChatGPT account serves the default Sol profile (`gpt-6.2-sol`); no model pin is needed.
The repair task runs that model directly, without the authoring workers' access probe and fallback
chain. When it is refused, the `codex` provider fails and the task falls through to `api`. The host
checks (`--check`, which the installer runs) therefore send the model one tiny request and fail when
Codex confirms the refusal. They report `not checked` while the subscription could take no task (such
as logged out, expired, over its pace or unmeasurable), and `not confirmed` after any other failure.

An account without the model and a Codex CLI too old for it can get the same refusal: the server answers
`model_not_found` ("The '<model>' model is not supported when using Codex with a ChatGPT account."), and
Codex may first warn "Model metadata for `<model>` not found" in either case. A refusal that says the
model "requires a newer version of Codex" points at the CLI. Check `codex --version` first: Codex's
model catalog lists 0.166.0 as the minimum client for `gpt-6.2-sol`. To update it, run
`npm install -g @openai/codex@latest` and restart the worker. On 2026-11-05 chungus had 0.154.0, which
failed this way on `gpt-6.1-sol`; 0.166.0 answered normally on the same Pro account.

### Install and update

```sh
~/TauCetiQueue/services/queue/install-repair.sh                   # origin/main (clones ~/TauCetiQueue when absent)
~/TauCetiQueue/services/queue/install-repair.sh --revision <sha>  # a pinned revision
~/TauCetiQueue/services/queue/install-repair.sh --instance 2      # another worker
~/TauCetiQueue/services/queue/install-repair.sh --instance 2 --when-idle   # restart once it holds no claim
```

The rules in [Install and update](#install-and-update) apply here too: no drop-ins, and origin/main HEAD
unless a human operator has given permission for another revision.

`install-repair.sh` is idempotent and live. It creates the worker's own release (as above), runs
`uv sync` there, writes
`~/.config/tauceti-queue/repair-environment` from `services/queue/repair-environment.example` when
absent (then review it: service URL, worker name, clone, task root, credential locations), clones the
content repository when absent, runs the worker's host checks, installs only this worker's unit
pointing at the release, enables and restarts it, and verifies that the unit is active, that its
main process runs from the release, and that the restarted process (the unit's `MainPID`) reports
itself serving at the release's revision in `<task root>/worker.json`. Exit 0 means the worker is serving;
1 a setup or host-check failure; 2 an inactive or silent unit, and the next step is
`journalctl --user -u tauceti-queue-repair -n 50`. `--no-restart` installs without interrupting a
running task. The queue service, its backup timer, the other workers and the fleet units are not
touched.

`--when-idle` waits for the worker to be between tasks before restarting it, so updating a worker
needs no ad hoc waiter. The signal is the queue's own record: the installer opens the controller's
database (`~/TauCetiQueue-data/queue.sqlite3`, read-only, so it runs on the controller's host) and
waits while `claims` has a row for the running worker with `released_at` unset. An expired claim
counts until the controller releases it (on its next tick), because a renewal waiting for the
controller's lock keeps it. The worker's name (for example `repair-2@tauchonki2`) is the `TAUCETI_QUEUE_WORKER` of the
unit's running process, read from its environment, so an environment file edited since the worker
started does not misname it; a unit with no running process has nothing to wait for. Before
installing anything it holds new claims on the running worker's task root: it takes an exclusive
flock on `<task root>/claim-hold.lock` (a second installer for the same unit waits for it) and
writes a token to `claim-hold.json`. The worker probes that lock in its serve loop immediately
before every claim; while it is taken the worker claims nothing and `worker.json` reports state
`held` with the token in `hold`. So a worker busy with a task finishes it and takes no other, and
the next task goes to another worker; without the hold a worker running back-to-back prepares could
claim the next one between two checks and never be seen idle. The installer waits until the running
process's `worker.json` echoes its token and the queue shows no claim, so a claim made just before
the hold landed is waited for rather than cut off. It prints what it is waiting for (at most once a
minute while nothing changes) and waits for as long as it takes unless `--idle-timeout SECONDS` is
given, after which it exits 3 without restarting. Anything it cannot read counts as busy. It waits
before choosing the revision, so a long wait installs origin/main as it is when the wait ends. The
hold lasts through the handoff (the release's copy inherits the lock and adopts the token) and the
build and host checks; right before the restart, without holding the releases lock, it checks the
confirmation and the queue again, placing the hold there if the first pass had no running process
to hold (a process systemd starts meanwhile runs the installed release and finds the hold, so a
unit with no running process needs no confirmation) or moving it if the environment file names
another task root. The hold is lifted right after the restart and ends with the installer's process
however it exits (including `--idle-timeout`), so a killed installer leaves none behind. One case stays outside it: a claim request that timed out on the worker's side but
that the controller commits later is a claim no process is running, so the restart cuts off no
work; the new process releases it (`release_stale_claims`) or it expires. A worker whose
`worker.json` has no `claim_hold` field predates holds: the installer warns and falls back to the
queue check alone, where a claim made between the last check and the restart is
interrupted like any restart (below). Neither the unit's processes nor
`worker.json` tell idle from busy: between rounds of a task the worker runs for minutes with no child
process, and `worker.json` stays `claiming` while a claimed task runs. `--when-idle` is parsed by the
copy of the installer you start, so start one that has it (fast-forward `~/TauCetiQueue` with
`git -C ~/TauCetiQueue pull --ff-only` when its working tree is older); an older copy stops with
`unknown argument`.

An instance uses `tauceti-queue-repair@NAME.service` and `repair-environment-NAME`. When that file
is absent, the installer copies the singleton's provider/cache configuration and supplies a distinct
worker identity and task root. Both service forms execute the virtual environment's Python directly,
so `MainPID` matches `worker.json`. `Restart=always`, `OOMPolicy=kill` and disabled start-rate limiting
keep worker-cgroup kills recoverable without an external restart loop or a new memory cap.

A restart (or `systemctl --user stop`) sends SIGTERM: a running agent is stopped, the attempt
abandoned, its claim released (`worker-stopped`) and its worktree parked as its batch's tree
(repair-task.md, "One tree per batch"). A task that has already
validated its chain finishes the push and submission first. `TimeoutStopSec=300`; a worker killed
beyond that leaves the claim to expire (`claim_ttl_seconds`, 900) and the task is re-exposed.

### Verify, logs, stop

```sh
cd "$(systemctl --user show -p WorkingDirectory --value tauceti-queue-repair)" && UV_NO_SYNC=1 uv run python -m tauceti_queue.repair_task --check   # tools, token, admin, service, clone, credentials, disk
systemctl --user status tauceti-queue-repair
journalctl --user -u tauceti-queue-repair -f
jq . "$(. ~/.config/tauceti-queue/repair-environment; echo "$TAUCETI_QUEUE_TASK_ROOT")/worker.json"
```

`--check` prints one line per host requirement and exits 1 when any fails, naming the token's source
and the login, never the token, and whether the api key is set, never the key. `worker.json` is the
worker's heartbeat: `pid`, `revision` (read once at startup from the release), `state` (`starting`, `claiming`, `running`, `idle`, `held`, `stopping`, `stopped`), `claim_hold` (the hold lock it probes) and `hold` (the token while held),
`tasks`, `outcomes` by status, `providers` (per provider: `ran`, `skipped`, `failed` counts), `errors`
and `last_error`, `last_outcome` (with the task's `provider` and `provider_attempts`), `started_at` and
`updated_at`. The service side of the same facts is
`status.head.claim` (the worker name and expiry while a task is claimed) and the task's outcome in
the status document. Each task's record is `<task root>/tasks/<id>/` (`task.json`, `outcome.json`,
`logs/` with the agent transcript, prompt, push and build logs).

To stop the worker: `systemctl --user stop tauceti-queue-repair` (a running task is abandoned and
its claim released, as above); to stop it from coming back, `systemctl --user disable --now
tauceti-queue-repair`. To stop without interrupting a task (finish the current one, claim no more),
stop it right after `worker.json` reports `idle`. For instances 2 and 3, use
`tauceti-queue-repair@2.service` and `tauceti-queue-repair@3.service` in the same commands. Current repair workers use these units even
without lingering; the host limitation concerns user-manager loss and reboot startup.

If a head repair task has no live claim for `stall_interval_seconds`, `/status` reports
`head.stall.kind = "task_unclaimed"`; after two intervals it also raises an alert. The clock starts
from task creation or the last actual claim end. New admissions cannot reset it. The existing
monitoring projection publishes the same condition.

## Public endpoint

`queue.taucetiproject.org` is served by a Cloudflare tunnel from the host to the local port. No
existing service in this organization uses a tunnel (bors and the GitHub state service are Cloudflare
Workers), so the steps are operator instructions in the `tauceti` Cloudflare account
(`ec2169bdf033f56b009956d4b64ba8ef`, zone `taucetiproject.org`):

1. Install `cloudflared` on the host (NixOS: `nix profile install nixpkgs#cloudflared`, or the package
   manager's `cloudflared`).
2. `cloudflared tunnel login` (opens a browser URL; choose the `taucetiproject.org` zone), then
   `cloudflared tunnel create tauceti-queue`. Note the tunnel UUID; the credentials file is written to
   `~/.cloudflared/<uuid>.json`.
3. Copy `services/queue/cloudflared.yml` to `~/.cloudflared/config.yml`, replace `TUNNEL_ID` with the
   UUID and the home directory with the account's; it forwards `queue.taucetiproject.org` to
   `http://127.0.0.1:8780` and answers 404 for anything else.
4. DNS: `cloudflared tunnel route dns tauceti-queue queue.taucetiproject.org` creates the proxied CNAME
   in the zone (or add it in the dashboard: CNAME `queue` to `<uuid>.cfargotunnel.com`, proxied).
5. Install and start the tunnel unit:
   `install -m 0644 ~/TauCetiQueue/services/queue/cloudflared-tauceti-queue.service ~/.config/systemd/user/ &&
   systemctl --user daemon-reload && systemctl --user enable --now cloudflared-tauceti-queue`
   (the current deployment uses this unit even without lingering; see Current deployment).
6. Check `curl -s https://queue.taucetiproject.org/healthz` reports the same `service.revision` as the
   local `/status`.
7. Create and activate the App webhook, as an organization owner on the App's settings page: tick
   Active, set the webhook URL to `https://queue.taucetiproject.org/webhook/github`, paste the secret
   from `github-webhook-secret` (content type JSON, SSL verification on) and save; then on "Permissions
   & events" subscribe to the eight events the registration script lists (pull request, pull request
   review, issue comment, status, check run, check suite, push, workflow run) and save. GitHub sends a
   `ping` on the first save. Confirm with the App's JWT: `GET /app/hook/config` shows the URL, `GET /app`
   lists the events, `GET /app/hook/deliveries` shows 2xx statuses, and `status.webhooks.received` on
   the service grows.

The tunnel carries only `/status`, the feeds, the webhook receiver and the admin endpoint; the admin
endpoint authenticates the operator's GitHub token and the webhook receiver verifies the HMAC, so no
Cloudflare Access policy is needed for increment 1.

## Backups

`services/queue/backup.sh` takes an online SQLite backup (the backup API through Python's stdlib, so
the service keeps running and the copy is a consistent snapshot), verifies it with `PRAGMA
integrity_check` and keeps the newest 14 copies in `~/.local/state/tauceti-queue/backups/`. The
installer enables `tauceti-queue-backup.timer`, which runs it daily at 03:17 UTC. Without lingering,
an enabled user timer is not guaranteed to survive logout or recover after reboot; inspect its actual
state (Current deployment). Run the backup by hand before any risky change:

```sh
~/TauCetiQueue/services/queue/backup.sh            # configured database, default directory
~/TauCetiQueue/services/queue/backup.sh --keep 30
```

Restore: stop the service, move the live `queue.sqlite3` (and its `-wal`/`-shm` files) aside, copy the
chosen backup to `queue.sqlite3`, start the service, and check `/status` shows the expected head and
approved inputs. Pending GitHub side effects are replayed by their idempotency keys; a restored store
that is older than GitHub reconciles on restart, which is the same path as recovery from a crash.

## Clone maintenance

The controller fetches, writes refs and builds chains in its content clone constantly, so the clone
needs Git maintenance, and Git's automatic maintenance does not suit it: it ran detached from the
controller's fetches inside the service, where a restart could kill it and leave
`objects/maintenance.lock` behind, after which Git silently skipped every later run. By 19 November
loose refs, loose objects and thousands of packs had made each fetch of a new PR head take 20 to
30 s. The installer therefore sets `maintenance.auto false` in the clone and enables
`tauceti-queue-clone-maintenance.timer`, which runs `services/queue/clone-maintenance.sh` hourly at
the lowest CPU and I/O priority. The script runs only tasks that are safe beside a live user of the
repository (`pack-refs`, `loose-objects`, `incremental-repack`, `commit-graph`), never `gc` or a
prune of unreachable objects the queue may still reference. A maintenance lock older than six hours
that no running Git maintenance holds is removed first. To run it by hand:

```sh
nice -n 19 ionice -c3 ~/TauCetiQueue/services/queue/clone-maintenance.sh
```

## Verification after a deploy

After every `install.sh` (and after any restart), in this order:

1. **Revision.** `uv run tauceti-queue status --expect-revision <installed sha>` (the installer does
   this; `services/queue/release.sh status` shows the sha each unit names and runs)
   exits 0; `service.started_at` is after the restart; `service.controller` is `running` (`unavailable`
   with a reason means a component is missing from this revision).
2. **The two feeds answer.** `curl -s https://queue.taucetiproject.org/api/observation | jq .schema`
   is `tauceti-bors.observation/v1` and `curl -s 'https://queue.taucetiproject.org/repositories/1/candidates?base=main' | jq .schema`
   is `tauceti-bors.candidates/v1`; both carry the same batches the status document shows.
3. **Webhook deliveries arrive.** The App's Advanced page lists recent deliveries with 2xx responses
   after the restart (redeliver one if the repository is quiet), and the delivery journal under
   `log_dir` records them; `journalctl --user -u tauceti-queue` shows them applied.
4. **A repair task is claimable.** `status.pending_task` names the task when the head has a source
   failure; a worker's claim (stream G) succeeds exactly once and status shows the claim with its
   worker and expiry. When no head is failing, the shadow task from the live Bors failure stands in.
5. **No new condition.** `status.conditions` is empty, or every entry predates the deploy.

## Runtime settings

The runtime controls change without a PR, through the admin endpoint:

```sh
uv run tauceti-queue settings show
uv run tauceti-queue settings set insertion_age_window 8
uv run tauceti-queue settings set repair_concurrency 3 --token "$(gh auth token)"
uv run tauceti-queue settings set background_start_limit 2
uv run tauceti-queue settings set approval_poll_interval_seconds 600
uv run tauceti-queue settings set insertion_probe_budget_seconds 10
uv run tauceti-queue settings set lost_run_seconds 14400
uv run tauceti-queue settings set pre_rebase_enabled false
```

`settings set` posts `{"<key>": <value>}` to `/admin/settings` with the operator's GitHub token
(`--token`, else `GITHUB_TOKEN`, else `gh auth token`) as a bearer token; the service checks
repository-admin permission on `TauCetiProject/TauCeti` with the same predicate as the security audit
(`tauceti_worker/security_audit.py::require_admin`). A change applies to new scheduling decisions,
is persisted in the store, and appears in `status.settings` immediately. Every key of the controller's
`DEFAULT_SETTINGS` can be set, and the value is parsed by the type of its initial value (below);
anything else is rejected before the request is sent. `/admin/settings` itself takes one JSON object
of keys to values, refuses the whole request when any key is unknown, and checks each value's type;
a retired key (`base_cache_recheck_seconds`, `base_cache_alert_seconds`) is accepted and ignored,
by `settings set` too.
`--url` points the command at the public endpoint when run from another machine. What each setting
means is in the settings table of [controller.md](controller.md); `insertion_probe_budget_seconds` and
`outbox_drain_budget_seconds` bound one pass's insertion probes and outbox pushes in wall-clock seconds
(Monitoring below).

| setting | initial | value |
| --- | --- | --- |
| `insertion_age_window` | `16` | integer, at least 1 |
| `open_batch_limit` | `2` | integer, at least 0 |
| `repair_concurrency` | `1` | integer, at least 1 |
| `background_start_limit` | `2` | integer, at least 0; 0 disables new background claims |
| `stall_interval_seconds` | `900` | integer, at least 1 |
| `critical_lean_jobs` | `32` | integer, at least 0; at most 16 (the per-build cap) turns the host-wide Lean job budget off (Repair workers below) |
| `repair_lean_job_budget` | `48` | integer, at least 0; 0 turns the host-wide Lean job budget off |
| `prepare_whole_library_checks` | `false` | `true` or `false`; false: a prepare's worker checks leave the audit's import and axiom scan to CI (decision 395 C); the whole-library lint always runs |
| `module_time_new_limit_seconds` | `300` | integer, at least 0; a prepare removes a member that adds a module slower than this, alone (decision 395 B); 0 turns the rule off |
| `module_time_slowdown_percent` | `150` | integer, at least 0; a prepare removes a member that makes a module it changes slower than this percentage of its earlier time and by more than `module_time_slowdown_seconds`; 0 turns the rule off |
| `module_time_slowdown_seconds` | `60` | integer, at least 0 |
| `module_time_queue_factor_percent` | `150` | integer, at least 0; how much slower a module builds in a typical prepare than alone (measured 1.54 times, 16 Dec 2026); the prepare's times are divided by it to pick the modules measured alone; 100 or 0 takes them as they are |
| `publication_enabled` | `false` | `true` or `false` |
| `claim_ttl_seconds` | `900` | integer, at least 0 |
| `dispatch_timeout_seconds` | `600` | integer, at least 0 |
| `dispatch_timeout_max_seconds` | `2700` | integer, at least 0; the dispatch timeout doubles per late dispatch in a row up to this |
| `late_run_scan_seconds` | `300` | integer, at least 0; 0 turns the search for late runs of closed attempts off |
| `lost_run_seconds` | `14400` | integer, at least 0 |
| `infrastructure_retry_backoff_seconds` | `60` | integer, at least 0 |
| `inference_failure_threshold` | `3` | integer, at least 0 |
| `inference_hold_backoff_seconds` | `60` | integer, at least 0 |
| `inference_hold_backoff_max_seconds` | `3600` | integer, at least 0 |
| `outbox_retry_seconds` | `30` | integer, at least 0 |
| `outbox_retry_max_seconds` | `900` | integer, at least 0 |
| `polling_interval_seconds` | `60` | integer, at least 0 |
| `approval_poll_interval_seconds` | `900` | integer, at least 1 |
| `github_background_floor` | `1000` | integer, at least 0; queue App requests left at which admission reads wait for the reset |
| `admission_evidence_mode` | `off` | `off`, `shadow` or `events`; see "Admission evidence shadow" below |
| `admission_local_merge_base` | `false` | true takes a GitHub PR's merge base from the local clone when it is complete and the merge base is unique there, instead of the compare API; `status.admission.merge_base_sources` counts both |
| `admission_insertion_check` | `false` | true re-reads a GitHub PR's admission inputs (one GraphQL call) before its approved head joins a batch, and holds the insertion unless they match what admission evaluated |
| `withdrawal_comment_enabled` | `false` | true posts one comment per head when the review policy withdraws a person's approval, linking the scoreboard and naming its missing and non-green rows; false withdraws silently |
| `status_notices_enabled` | `false` | true keeps one status comment per approved head (decision 263): posted when a person approves it or when it enters staging, edited in place on a push while it is a member, on landing, on leaving a batch and on withdrawal while it waits; rendered from the store when published |
| `command_replies_enabled` | `false` | true replies to a refused `bors r+` with the reason, and to every `bors r-`/`bors cancel`, withdrawn or refused |
| `forgejo_commands_enabled` | `false` | true reads `gerat`/`bors` commands on Forgejo PRs from the comment feed and runs each once, as GitHub's are run, with the commenter's Forgejo repository permission (docs/queue/mixed-sources.md) |
| `status_notice_url` | `https://ci-data.taucetiproject.org/queue/pr/{number}` | the live progress link in notices and replies; `{number}` and `{forge}` (`github`/`forgejo`) are filled in; without `{forge}` a Forgejo link gets `?forge=forgejo` |
| `membership_label` | `bors-staging` | text |
| `repaired_label` | `repaired-in-queue` | text; empty disables |
| `insertion_probe_budget_seconds` | `20` | integer, at least 0 |
| `outbox_drain_budget_seconds` | `20` | integer, at least 0 |
| `prepare_open_batches` | `true` | `true` or `false` |
| `prepare_min_members` | `20` | integer, at least 0 |
| `prepare_quiet_seconds` | `600` | integer, at least 0 |
| `pre_rebase_enabled` | `true` | `true` or `false` |
| `pre_rebase_takeover_seconds` | `1200` | non-negative integer |
| `pre_rebase_overlap_enabled` | `true` | `true` or `false`; pre-rebase the batch behind the next one onto the next batch's pre-rebased chain while that is prepared ([controller.md](controller.md), "Pre-rebase behind the next batch") |
| `pre_rebase_handoff_enabled` | `true` | `true` or `false`; at the handoff, supersede a young claimed resolution of the batch behind onto the old pre-rebased tip, and seal a batch when its pre-rebase onto the head's tip becomes a task ([controller.md](controller.md), "Pre-rebase behind the next batch") |
| `late_successor_insertion_enabled` | `false` | `true` or `false`; between a landing and the end of the next batch's preparation, keep the batch behind it open to PRs that share no file with the batches ahead ([controller.md](controller.md)) |
| `prepare_pre_rebased` | `true` | `true` or `false` |
| `parallel_check_enabled` | `false` | `true` or `false` |
| `early_staging_enabled` | `false` | `true` or `false` |
| `early_staging_infrastructure_retries` | `1` | non-negative integer |
| `attested_landing_enabled` | `false` | `true` or `false` |
| `base_cache_endpoint` | `https://cache.taucetiproject.org/revisions` | text; empty skips the published-base lookup, whose only effect is the `dispatch-unpublished-base` journal entry: a head on a base with no published Lake map is dispatched at once, its staging building what it cannot restore ([controller.md](controller.md), CI section; decision 425) |
| `withdraw_emptied_at_adoption` | `true` | `true` or `false` ([reject-empty-commits.md](reject-empty-commits.md)) |
| `infrastructure_failure_limit` | `5` | integer, at least 0; 0 disables the automatic backoff ([escalation.md](escalation.md)) |
| `automatic_retry_seconds` | `1800` | integer, at least 0; below 60 counts as 60 |
| `automatic_retry_max_seconds` | `14400` | integer, at least 0 |
| `escalation_alert_seconds` | `86400` | integer, at least 0 |
| `repair_stall_checkpoints` | `3` | integer, at least 0; 0 disables stalled-repair detection ([escalation.md](escalation.md), "Stalled repair") |
| `repair_stall_releases` | `4` | integer, at least 0; 0 disables stalled-repair detection from identical releases ([escalation.md](escalation.md), "Stalled repair") |
| `repair_stall_retry_seconds` | `1800` | integer, at least 0; below 60 counts as 60 |
| `repair_stall_retry_max_seconds` | `14400` | integer, at least 0 |
| `head_progress_alert_seconds` | `10800` | integer, at least 0; 0 disables the head-progress alert |
| `stalled_head_eject_releases` | `6` | integer, at least 0; releases or rejected results of an emergency head's repair (or an ordinary head's, with `stalled_head_eject_ordinary`) without an adopted result before the controller ejects it; 0 disables this rule ([escalation.md](escalation.md), "Ejecting a stalled emergency head") |
| `stalled_head_eject_seconds` | `10800` | integer, at least 0; time without an adopted result (with at least 3 releases or rejected results) before the controller ejects an emergency head; 0 disables this rule |
| `stalled_head_eject_ordinary` | `false` | `true` or `false`; apply the two rules above to an ordinary head: pull the member its stalled task names, else requeue the batch once ([escalation.md](escalation.md), "Pulling a stalled ordinary head") |
| `emergency_enabled` | `false` | `true` or `false`; accept `bors emergency` requests (below, after Rebuilding the head) |
| `emergency_evict` | `false` | `true` or `false`; let the emergency batch take the head from a running head that is neither about to land nor publishing its final oleans |
| `bump_auto_emergency` | `false` | `true` or `false`; land the open Mathlib bump PR through the emergency lane on its own (below, "Automatic Mathlib bumps") |
| `bump_auto_toolchain` | `false` | `true` or `false`; also land a bump that moves `lean-toolchain`; `false` lands Mathlib-only bumps |
| `bump_auto_window_start_hour` | `14` | integer, UTC hour from which an automatic bump may start (14 UTC is 01:00 AEDT) |
| `bump_auto_window_end_hour` | `18` | integer, UTC hour from which none may start; a window may wrap past midnight, and start = end is never |
| `bump_auto_min_gap_seconds` | `144000` | integer, at least 0; how long after the previous automatic bump ended the next may start (40 hours) |
| `bump_auto_max_seconds` | `14400` | integer; an automatic bump not landed this long after it started is withdrawn; 0 starts none |
| `bump_auto_blocked` | `false` | `true` or `false`; set by the controller when an automatic bump is withdrawn or ends without landing (other than a conflict with `main` before it held the head); while `true` none starts. Set it back to `false` to resume |
| `forgejo_placement_enabled` | `true` | `true` or `false`; `false` keeps waiting Forgejo inputs out of insertion while Forgejo is unavailable ([mixed-sources.md](mixed-sources.md), "Landing GitHub work while Forgejo is unavailable") |
| `forgejo_recent_listing` | `true` | `true` or `false`; between full Forgejo listings, list the open Forgejo PRs updated since the last listing on every pass ([mixed-sources.md](mixed-sources.md)) |
| `forgejo_recheck_seconds` | `21600` | integer, at least 0; a settled Forgejo PR whose listed facts are unchanged is evaluated again this long after its last attempt ([mixed-sources.md](mixed-sources.md)) |
| `control_lane_enabled` | `false` | `true` or `false`; stage GitHub control-file PRs in their own lane batch ([mixed-sources.md](mixed-sources.md), "The control-file lane"). Off (decision 344), an admin-approved control-file PR joins ordinary batches ("Admin scope grants in ordinary batches"); on is the rollback |
| `control_lane_yields_to_prepared` | `true` | `true` or `false`; the control-file lane batch waits one turn behind a next batch whose preparation on `main` is finished or claimed, instead of discarding it; `false` lets it overtake as before ([mixed-sources.md](mixed-sources.md), "The control-file lane") |
| `sprint_label` | empty | text; while set, only PRs carrying this label enter batches, and setting it dissolves the open batches (below, "Sprint mode"); empty is normal batching |

Escalations (the start and end of an infrastructure backoff) are sent as Zulip direct messages when
`TAUCETI_QUEUE_ZULIP_CONFIG` in `~/.config/tauceti-queue/environment` names a mode-0600 bot
configuration file; see [escalation.md](escalation.md), "Alerts and notifications". Progress
alerts (a stalled repair, a head without progress) are journal-only until
`TAUCETI_QUEUE_PROGRESS_ALERT_ZULIP_CONFIG` names a target ([escalation.md](escalation.md), "Stalled repair").


## Primary admission

The queue service evaluates published review evidence itself. `admission_source = "policy"`
uses the pure policy from the pinned TauCetiReview dependency, with explicit project configuration.
It runs no model and executes no PR code. The resulting input records the source review comment,
head, reviewed merge base and policy revision/digest as `admission_policy` evidence; it does not
claim to be an approval signed by the review App.

An infrastructure-only PR may instead carry a repository admin's explicit `bors r+`
or `bors merge` approval. When it has no current AI scoreboard, intake preserves
that recorded approval only while its exact head and merge base still match and
the approving account ID still has effective admin permission. Every changed path
must be outside the configured mathematics prefix and automatic allowed files;
mixed mathematics/infrastructure and pin-only PRs retain ordinary machine review.
A current negative scoreboard still rejects the PR. Permission-read failures leave
evaluation pending and prevent insertion. The decision records the human approval
and permission-check time, and the scope observation exposes its original evidence.
All staging build, audit, pin and scope checks remain required before publication.
An approval previously cancelled by policy needs a fresh operator command after repair.

A large refactor that machine review and PR CI cannot cover (a Mathlib bump combined with a
mechanical rewrite of thousands of files) may likewise be carried by a repository admin's own
exact-head `bors r+`, in place of a green scoreboard and green PR statuses. Intake keeps that
approval, whatever any scoreboard says, only while all of these hold: an admin's `large-refactor`
label is verified on the head (applied after the head's commit, no force push since); command
intake recorded the approval as an admin's own, and its head and merge base still match; every
changed path is under the mathematics prefix or is `lake-manifest.json` or `lean-toolchain`; the
diff guards the label does not lift (the new-file cap) pass; and, when a pin changes, the trusted
`check-bump.sh` verdict, run live, passes. An unreadable bump check leaves evaluation pending.
Apply the label after the final push, then post `bors r+`; any later push cancels the input. The
decision records the approval as `large_refactor_approval`. Staging's build, audit, pin and scope
checks still apply before anything lands.

The controller's own automatic Mathlib bump ("Automatic Mathlib bumps") stands in for that admin
label and `r+` on the bump App's PR. Intake keeps an approval of kind `bump_auto` only while the
automatic bump's live record names that input and head, the PR is the bump App's and carries no hold
label, its changed paths
include `lake-manifest.json` and nothing outside the mathematics prefix but the Lake pins
(`lean-toolchain` only while `bump_auto_toolchain` is on), no diff guard failed, and the live
`check-bump.sh` verdict passes; when any of these fails, the approval is withdrawn whatever the
scoreboard says. The decision records it as `bump_auto_approval`. Staging's checks
still apply, including the review-size file cap (a pin bump is exempt only from the line caps).

The existing approval-poll thread runs intake. Relevant authenticated webhooks persist dirty PRs
in `admission_work` in the existing SQLite database before acknowledgment. Reads and git fetches
happen outside the controller/database lock. Applying a result checks its generation and target
epoch, and commits the input and completed evaluation together. A newer event stays pending.

The same paginated discovery supplies PR, review-comment, label and commit-status inputs at
startup and every `approval_poll_interval_seconds`. Nested comment connections are completed.
Build changes invalidate decisions independently of PR `updated_at`; queue output and incidental
comments do not. A normal advance of the target that leaves the merge base unchanged creates no
new evaluation. Missing or incomplete source reads never imply approval or removal of unseen work.

Pending PRs have no invocation, PR-count or lifetime-attempt allowance. REST and
GraphQL waits retain their absolute server deadline. Intake does not sleep on an exhausted bucket;
other runnable work proceeds. Resident pagination buffers retain pages already read during a quota
wait. After a process restart the database still owns pending work and deadlines, and source
reconciliation restores observations. There are no admission workflow reruns or cache handoffs.

PRs waiting for the same API resource share its observed deadline in the existing database.
Advancing that deadline does not create another attempt or write for every waiting PR. Source
failures remain local to their PR, and urgent revocations can bypass the background floor while still
respecting actual server cooldowns. Startup restores these waits into the shared client, including
for newly observed PRs. Expected resource waits count as `deferred`, rather than poll errors.

An evaluation retains its FIFO place across resource waits, so completing a PR's source reads
does not require repeated rounds through the entire backlog. New input and genuine source
failures rejoin at the current time; a changing or failing PR therefore lets other work proceed.
The last-attempt timestamp and oldest-pending age remain separate diagnostics.

Background reads run at full speed while the queue App installation has more than
`github_background_floor` requests left in the current window (REST requests and GraphQL points
are separate buckets). At or below the floor they stop until that bucket resets: the evaluation
is deferred to the reset time, and the floor stays available to queue/CI calls, commands,
queued-review revocations and final head/CI fences, which receive priority. The floor applies only
to the installation's quota; requests made with another token are never counted against it. Source preparation resumes at the next eligible read without
restarting from its first request. The final fence reads current CI independently of PR timestamps.
An approved input with a pending review change cannot be inserted until evaluation completes;
the same check protects a replay that was already in progress when the change arrived.

Admission evidence shadow (decision 38 step 4, slice 1). With `admission_evidence_mode` set to
`shadow`, the service keeps each GitHub PR's admission evidence (head, base, labels, body, every
comment id with the bodies of scoreboards and recovery requests, and the newest status per head
and context) in `admission_evidence*` tables, filled from verified webhook deliveries and from each
full read (`tauceti_queue/admission_evidence.py`). Before each full read refreshes the cache, the
same policy evaluates the cached evidence, with the merge base and paths from the local clone, and
`status.admission.evidence.shadow` counts the outcome: `match`, `race` (a delivery arrived during
the read), `unseeded`, `gap` (GitHub's comment count disagrees), `status-order-unknown`, `merge-base-unknown`,
`paths-unknown` or `mismatch`, with the differing fields and, for a verdict difference, its
direction (`cache-would-admit`, `cache-would-refuse`, `cache-keeps`, `cache-revokes`); mismatches
are also journaled as `admission-shadow`, and `with_differences` counts every comparison that found a difference, whatever its outcome. The shadow makes no GitHub request and never changes a
decision; `off` (the default) writes nothing. Switch it live with `tauceti-queue settings set
admission_evidence_mode shadow`.

`events` (slice 5) keeps the shadow and changes two things. Each evaluation reads the PR, its
labels, every comment and the head's statuses with one GraphQL call
(`GitHubAdapter.admission_snapshot_single`), takes the merge base and paths from the clone, and
runs the same policy; self-tested bump-guard reads stay live and are fenced again
afterwards. A PR whose read one response cannot complete (over 100 comments or labels), whose
head commit does not match, or whose merge base the clone cannot vouch for takes the full read as
before; `status.admission.snapshot_sources` counts both paths. And a commit status delivery
that leaves the cached state of its commit and context unchanged no longer re-dirties the PR. The
check before insertion (`admission_insertion_check`) should be on before `events` is.

Insertion check (decision 38 step 4, slice 3). `is_current` consults only the queue's own
records, so a lost webhook could let a revoked review, an edited scoreboard or a failed status
reach a batch until the next discovery pass. With `admission_insertion_check` true, after a clean
replay and before a GitHub input joins a batch, the service re-reads the PR's head, target,
state, labels, body, every comment and the head's statuses in one GraphQL call (more pages for
over 100 comments or labels) and compares their digest with the one admission evaluated. A
difference, or a read that fails, holds the insertion: the input stays waiting with
`last_probe = admission-recheck`, the PR is evaluated again at once, and the counter
`insertion_checks_held` and the journal kind `insertion-check-held` record it;
`insertion_checks_passed` counts insertions that passed. Forgejo inputs keep their current checks.

Manual withdrawal records a separate head/authorization fence, even before the first policy
evaluation. CI/configuration changes, incidental review edits and repeated polls cannot revive it.
A fresh published review round (or a new review comment) after withdrawal can supply fresh intent;
an explicit operator approval can too. Already-inserted membership remains governed by the normal
queue rules. Late legacy eligibility checks and automatic review-App commands are ignored in
policy mode. The old eligibility consumer is available only through an explicit pre-cutover
configuration; there is no automatic change of admission owner.

At cutover, legacy withdrawals retain their recorded journal or rejection-evidence time. A new
review comment created after that boundary can restore approval. If legacy records do not retain
the earlier review authorization, an edit to an old comment cannot prove fresh intent; a new
comment or explicit operator approval is required. Missing withdrawal history is held conservatively.

`status.admission` reports the active source, policy digest, pending count, oldest pending time,
and pending PRs with attempt time, retry deadline, resource and last error. The existing
`approvals.last_poll` field carries the intake summary. Successful decisions are journaled as
`admission-evaluated`, including their reason and where the evaluation's time went: `seconds` in
all, `read_seconds` reading the source, `fetch_seconds` of that fetching into the clone, and
`lock_seconds` waiting for the controller lock. Each completed discovery pass is journaled as
`admission-discovered` with the open PRs it listed, its pages, its `seconds`, and the
`evaluation_seconds` it spent on the urgent evaluations made between pages.
`admission_evaluations` and `admission_approvals` count completed work. `tauceti-queue reconcile-approvals` wakes this same intake path for diagnosis;
routine progress does not require that command.

To switch an existing eligibility deployment, back up the database, verify its process supervisor,
deploy the service live with `admission_source = "policy"`, and verify that source and revision in
status. Then retire TauCeti's separate `auto-merge`/`merge-sweep` workflow execution and calls to
merge-only evaluation, leaving review publication and ordinary CI enabled. The service ignores
in-flight old publications from the moment it switches. Preserve worker/CI admissions throughout.
Verify pending work, useful admissions/landings and restart recovery from the same database.

Inference failure never transfers this repository back to legacy Bors. Deterministic intake
continues to use valid existing review evidence; repair-dependent tasks retain membership and
source under the existing inference hold and retry automatically when a provider returns.
`MERGE_BACKEND=bors`, Bors-compatible commands, feed schemas and hostnames remain compatibility
surfaces for this engine. TODO: make this same queue operate without inference using splitting;
the design is deferred and hold-and-retry is interim behavior.

## Original Bors cutover

Preconditions (plan, "Transition to production"): the rehearsal on
`TauCetiProject/TauCetiQueueScratch` passed. There is no shadow period (operator decision,
2026-11-04): the live rehearsal on the scratch repository is the check before cutover. The cutover
itself is one setting change with two halves, made together, nothing drained:

1. Take a backup (`backup.sh`).
2. Leave the TauCeti repository variable `MERGE_BACKEND` at `bors`. The service is a drop-in for
   Bors's commands, dispatch, statuses and feeds, and every workflow caller only distinguishes
   `bors` from anything else (`docs/queue/github.md`, "MERGE_BACKEND"): `pr-build.yml` and
   `retry-ci-status.yml` verify scope approvals against the observation feed under `bors`,
   `queue-release.yml` is skipped under `bors`, and TauCetiReview's `merge-only.yml` and
   `merge-sweep.yml` publish `merge eligibility` checks and leave admission to the selected backend
   under `bors`. The cutover is therefore not a variable change: save Bors's two feeds first, then
   point the `bors.taucetiproject.org` hostname (the feeds the workflows read) and the TauCeti
   webhook deliveries at the service by suspending the `tau-ceti-bors` App installation, and enable
   the service's publication. Bors receives no further deliveries from then on; the service's own
   approval intake is authoritative.

   ```sh
   curl -s 'https://bors.taucetiproject.org/repositories/1/active-batches?base=main' > /tmp/bors-active-batches.json
   curl -s 'https://bors.taucetiproject.org/repositories/1/candidates?base=main' > /tmp/bors-candidates.json
   ```

3. Import Bors's state, once, immediately after suspending the Bors installation and before
   enabling publication (the service is still in shadow mode and admits nothing of its own yet):

   ```sh
   uv run tauceti-queue import-bors --feed /tmp/bors-active-batches.json \
       --candidates /tmp/bors-candidates.json --candidates ~/tmp/bors-journal/candidates-*.json --dry-run
   uv run tauceti-queue import-bors --feed /tmp/bors-active-batches.json \
       --candidates /tmp/bors-candidates.json --candidates ~/tmp/bors-journal/candidates-*.json
   ```

   The dry run prints what the import would do: every member of a waiting batch, sealed or not,
   becomes an approved input at its head with its original admission age (`original_admitted_at` from
   the candidate journals; the journal is bounded to the 500 most recent admissions and 100 most
   recent candidates, so pass every saved journal you have; a member no journal covers is aged from
   the import time and its evidence says `age_source: import-time`), its reviewer and priority, with
   evidence `{"source": "bors-import", "batch_id", "feed_observed_at", ...}`; the live PR is read
   first and a closed, draft, moved-head or unknown PR is refused and listed with its reason. The
   members of Bors's running head are recorded as the service's external head (`status.external_head`),
   not as inputs: the service inserts into its open batch but seals no head until that head lands,
   which it observes as Bors's `Source-PR`-less squash commits on `main`, as the head tip becoming an
   ancestor of `main`, or as Bors closing the members with its `[Merged by Bors]` title. Re-running the
   command imports nothing already present and reports the counts; if Bors's head is no longer running
   in a fresh feed (it landed, failed or was cancelled) the re-run releases its unlanded members to
   approved inputs with their ages, and `--release-head` does the same without a fresh feed. Note that
   a suspended Bors installation cannot land its head: if the head is still running at cutover, wait
   for its landing before suspending, or release it after.
4. Enable publication: set `publication_enabled = true` in `config.toml` and run
   `systemctl --user restart tauceti-queue`, then confirm `service.mode` is `production` in status.
   (The file's value is a seed: if an operator has set `publication_enabled` through
   `settings set`, that value stands and is changed the same way.)
   (A restart is needed because this flag is process configuration, not a runtime setting; it is the
   deliberate friction of the plan's "one setting change".) Status shows the imported inputs under
   `waiting`, Bors's head under `external_head` until it lands, and the first head when it seals.
5. Watch the first three heads as the plan's "First week" says, run the journal report daily, and
   watch `status.approvals.polled`: approvals the poll finds that no delivery brought mean the webhook
   path is not reaching the service.

### As executed on 2026-11-04

The sequence and times are in [status.md](status.md), "Cutover". Two facts the steps above did not
know: `bors.taucetiproject.org` was not a DNS record but a Workers Custom Domain of the `tauceti-bors`
Worker (Bors runs as a Cloudflare container behind it), and a custom domain takes precedence over any
DNS record, so the switch was `DELETE /accounts/ec2169bdf033f56b009956d4b64ba8ef/workers/domains/<id>`
(the wrangler OAuth token on chungus2 has that scope; its definition is saved as
`~/tmp/bors-journal/bors-worker-custom-domain-2026-11-04.json` there) followed by the CNAME `bors` to
the tunnel, which `cloudflared tunnel route dns` had already added. And the queue App had to be added to
`TauCetiProject/TauCeti`'s `merge-queue-main` ruleset bypass actors and to the classic protection's
pull-request bypass allowances (both via the REST API as an organization owner), or the fast-forward of
`main` is refused.

Rollback is the same two halves in reverse: restore the `tau-ceti-bors` installation and hostname (the
hostname by `POST /accounts/<account>/workers/domains` with the saved definition: `hostname`,
`service: tauceti-bors`, `environment: production`, `zone_id`) and
set `publication_enabled = false` (restart). The service returns to shadow mode with its records intact; Bors
resumes approval intake. Approved inputs the service holds at that moment are re-approved under Bors by
their authors or the review App; the service's observation feed lists them.

### Forgejo Stage 1 authority transfer

The [Stage 1 cutover runbook](../forgejo-stage1-cutover.md) defines a separately
authorized transfer to human-operated Forgejo development. While that authority
transfer is active, keep the old GitHub queue's persisted `publication_enabled`
setting false and its service disabled. Do not use the Bors rollback above to
restore a second GitHub merge writer.

`services/queue/install.sh` enables and starts the controller even with
`--no-restart`. Do not run it on a host fenced for Forgejo cutover without the
explicit authority decision. Preserve the host's deployment notice, old ledger,
prepared work, and configured settings; a file seed or fresh database must not
silently restore publication. The GitHub mirror can share the old queue App
identity, so a branch exception alone does not distinguish those processes.

`services/queue/install-repair.sh` also enables its unit with `--no-restart`.
Keep it out of updates to a fenced host without the explicit authority decision.
Record the identity behind each repair token and fallback login; retain any
repository-admin credential only in the named administrative profile, outside
retired unattended repair runtimes.

This is a cutover condition, not an instruction to stop current production during
preparation. Keep normal worker/CI admissions enabled until the authorized
project-specific authority switch.

### Rebuilding the head

`POST /admin/rebuild-head` (bearer token of a repository admin, body `{}`) rebuilds the head's chain
from its members' accepted heads on the head's base, supersedes its open task, advances the version
and lets the next tick dispatch a fresh attempt. It is for a head whose commits must be regenerated
without a source change, for example after a chain tool fix changed the commit message format and the
head's CI failed on a consequence of the old format; it is refused while the head is claimed and when a
member carries agent edits, which a rebuild would discard. `POST /admin/retry-ci` stays the action for
persistent infrastructure failures; automatic retries continue with capped backoff.

### Pulling the PR that blocks the head: `gerat eject`

When one member stops an ordinary head from landing (its repair task is given back again and again,
or its failure cannot be repaired), a repository admin comments `gerat eject` on that PR. `gerat r-`
cannot do this: it refuses a member of a sealed head (`sealed`). The head batch ends at once (a live
repair claim is released and its CI run cancelled), its other members wait again in their original
order with their approvals kept and form the next batches, and the PR's approval is withdrawn as
`gerat r-` would; a new `gerat r+` brings it back. The reply lists the refs that keep the repair work
so far: `refs/tauceti-queue/batches/<id>/v<version>` and the open task's latest retained
submissions. It is refused for a PR that is not in the head, for an emergency head (use `gerat
emergency-`, then `gerat r-`) and for a head about to land. The journal has `head-pull` and
`head-pulled` entries naming the admin.

With `uv run tauceti-queue settings set stalled_head_eject_ordinary true` the controller does the
same by itself when the head's repair stalls without submitting anything, pulling the member the
failure names, or requeueing the whole batch once when it names none, with an escalation each time
([escalation.md](escalation.md), "Pulling a stalled ordinary head"). It is off by default until the
attribution follow-ups in https://github.com/TauCetiProject/TauCetiWorker/issues/1250 are addressed; `gerat eject` works
either way.

### Sprint mode: batching only PRs with one label

For a sprint on a set of PRs (all labelled, say, `grh`), the queue can batch only those PRs:

```sh
uv run tauceti-queue settings set sprint_label grh   # on
uv run tauceti-queue settings set sprint_label ""    # off: normal batching
```

Setting the label dissolves every open batch (ordinary and control-file lane; not the emergency
batch, nor a head the emergency batch evicted, which becomes the head again after it). Their members go back to waiting at their original age with their approvals kept and their
repair edits discarded; their open
tasks are superseded, claims released and CI runs cancelled; the journal has a `sprint-evicted` entry
per batch and one `sprint-started`. The head is never touched and lands normally. From then on only
waiting inputs whose PR carries the label (case-insensitive) enter batches; every other approved
input keeps its approval and waits. Clearing the setting returns to normal batching with nothing to
undo. Changing to another label dissolves the open batches again.

The controller reads a PR's labels at approval, from `labeled`/`unlabeled` webhooks, and from every
GitHub and Forgejo discovery listing, and keeps them on the waiting input (`inputs.labels`). Switching
the sprint on requests a discovery listing at once, so labels added since approval are seen within
one listing (a few minutes); a label added later is seen by the next webhook or listing. The
listings are those of policy admission (`admission_source = "policy"`, as deployed); under the older
eligibility poller only approval-time labels and webhooks are seen. The emergency lane is separate:
an open emergency batch is kept, and `bors emergency` (with `emergency_evict` too) still lands any PR
it is asked to, labelled or not.

### Landing a PR urgently: `bors emergency`, not an admin merge

Approval and speed are separate commands. An admin's `gerat r+` (or `bors r+`) on a PR that changes
human-owned paths (`AGENTS.md`, `README.md`, docs, `.github/`, `scripts/`) only authorizes their
scope: the PR joins ordinary batches like any other ([mixed-sources.md](mixed-sources.md), "Admin
scope grants in ordinary batches"). To make any approved PR faster, choose one:

- `gerat p=10` (or `gerat r+ p=10` when approving): ahead of lower priorities in the insertion
  window, so it normally joins the next ordinary batch; no batch is overtaken. A reviewer may set it.
- `gerat emergency`: lands it next, as below; admins only.

To land an approved PR ahead of the queue (a harness or staging fix, a broken `main`), a repository
admin comments `bors emergency` on it (withdraw with `bors emergency-`), or runs
`uv run tauceti-queue emergency TauCetiProject/TauCeti <pr> --reason "<why>"` (`emergency cancel ...`
to withdraw; `POST /admin/emergency` and `/admin/emergency-cancel` underneath). The command waits up
to 15 minutes for the answer, since the controller answers only once it holds its lock, which
recording a large batch's landing can keep for minutes; if the answer is lost anyway, the request
may still have been applied, so check `status`. Use this, not an admin
merge: an admin merge supersedes the running head's CI and leaves `main` on a revision only `ci.yml`
publishes (a change to a Lake build input then makes the next head's staging build cold), while the emergency lane lands the PR through the queue, as the next head in a batch of
its own, on a pass of its own staging run, with its Lake cache published. With `emergency_evict` off
the emergency batch waits for the running head to land. With it on (`uv run tauceti-queue settings
set emergency_evict true`), the emergency batch takes the head at once unless the running head is about
to land (a pending promotion, a pass, a successful run whose verdicts are being bound) or publishing its
final oleans; the evicted head's run is cancelled, it keeps its chain and claimed repair work, and it
becomes the head again when the emergency batch lands or ends. The journal's `evicted` entry says why
it was not protected. The PR must be approved at its live head first.
The lane is disabled until `uv run tauceti-queue settings set emergency_enabled true`; until then
every request is refused `disabled`. `status.emergency` shows the request, what it waits for and any
CI run still being cancelled.

An emergency batch that cannot make progress (its repair claimed again and again without a
submission, nothing landed for over an hour, no head CI run in progress) is pulled at once by any
operator agent, without asking, once a live status read shows that batch is the head: `gerat emergency-`,
then, once the batch has ended, `gerat r-` on its PR, checking that each took effect, keeping the repair
work, then a report to Kim ([escalation.md](escalation.md), "Pulling a stalled head"). A stalled
ordinary head is pulled at once the same way, with `gerat eject` on the blocking PR once the
controller has that command and `gerat r-` until then.

### Automatic Mathlib bumps

TauCeti's `update.yml` keeps one Mathlib bump PR open (`bump-mathlib/<target>`, authored by the
review App, `tauceti-review-bot[bot]`) while Fleet `bump` rounds repair it. It never retargets a red
bump: only once the bump's `build`, `bump-guard` and `scope` statuses have succeeded on its exact
head (with no other commit status failing or pending, no PR build running, and no `self-tested`
label) and its target is two days old does it move the same PR to a newer target. It merges `main`
into the head, adds the pin commit and pushes the same branch, so the PR number and labels are kept
and the branch name keeps the bump's first target; the manifest, not the branch name, names the
target (TauCetiTools `bump_latest.py`). The `hold` label stops the retarget (not `on-hold`, which PR
status reconciliation removes). The PR practically never goes green against a `main` that lands a
batch every hour or two, so bumps have landed only when an admin applied `large-refactor` and
commented `gerat r+` and `gerat emergency`. With `bump_auto_emergency` on, the controller does that
itself (`tauceti_queue/bump_auto.py`), at a quiet hour, about every two days.

It starts an attempt only when all of these hold:

- `bump_auto_emergency` and `emergency_enabled` are on, `bump_auto_blocked` is off, publication is on,
  policy admission runs (not the legacy approval poller) and `bump_auto_max_seconds` is above 0;
- the current UTC hour is in [`bump_auto_window_start_hour`, `bump_auto_window_end_hour`), by default
  14:00 to 18:00 UTC (01:00 to 05:00 AEDT);
- the previous automatic attempt ended at least `bump_auto_min_gap_seconds` (40 hours) ago, whatever
  its outcome;
- no emergency batch or emergency request exists;
- the queue is not stalled: no inference hold, no head-progress alert, no stalled repair of the
  head and no stalled-head ejection under way;
- exactly one open PR by the review App (GitHub account type `Bot`) has its head on a
  `bump-mathlib/` branch of TauCeti, and it targets `main`, is not a draft, is mergeable, carries
  none of `keep`, `hold`, `wip`, `human`, `do-not-close`, `stacked-pr`, `on-hold` or a
  `no_repair_labels` label, and is not already in the queue;
- its own changes (merge base to head, read in the controller's clone) include `lake-manifest.json`
  and nothing outside `TauCeti/` but the Lake pins, and include `lean-toolchain` only when
  `bump_auto_toolchain` is on; and its `lake-manifest.json` differs from `main`'s, so a PR whose pins
  `main` already has never lands its library changes alone.

A final read of the PR just before the approval checks again that it is open, not a draft, targets
`main`, is the bump App's, carries no hold label and has the same head.

The search for the PR (one GraphQL query, `author:app/tauceti-review-bot`) runs at most every five
minutes while the other conditions hold. An attempt then:

1. records itself (`state:bump_auto`, journal `bump-auto-start`);
2. approves the exact head with evidence of kind `bump_auto` (actor `controller:bump-auto`).
   Admission keeps that approval without a scoreboard or PR CI only while the record names this
   input and head, the PR is the bump App's, its paths are as above and the live Mathlib-bump check
   passes ("Primary admission"); otherwise the approval is withdrawn `review-unsafe`, even when a
   green scoreboard alone would keep a PR approved. The emergency lane also stages it only while the
   record vouches for it (a toolchain bump not once `bump_auto_toolchain` is off);
3. requests the emergency lane (surface `bump-auto`), so the PR becomes the next head in a batch of
   its own, with its own staging run and the queue's repair, as for an admin's `gerat emergency`;
4. posts a `:robot:` comment on the PR saying what it did and why, journals `bump-auto-started`,
   and sends the operator a direct message.

A refusal at step 2 or 3, or an approval of the PR made meanwhile by someone else, abandons the
attempt (journal `bump-auto-abandoned`) with no gap and no block; a manual approval is never taken
over or withdrawn. A start cut short by a restart is finished by the next pass only if its emergency
request was already made; otherwise its approval is withdrawn, the attempt abandoned, and the next
check (five minutes later) starts afresh from a new read of the PR. Every withdrawal acts only while
the PR's input is still the attempt's own. The emergency request and the record that it was made
commit in one transaction, with the start's journal entry, comment and escalation. The start also
runs staging's diff guards on the PR's own diff (a Lake-pin bump is exempt only from the review-size
line caps), and `on-hold` is an admission input, so adding it after admission evaluated the bump has
the PR evaluated again. When admission finds the approval no longer passes, it records the attempt's
withdrawal (`bump-auto-refused`, a block; `toolchain-off` when that is why, no block), the emergency
batch may no longer take the head, and the next pass ends it. Once requested, the attempt ends in one of these ways:

- **It lands.** `status.bump_auto.last` records it; the next may start after the gap.
- **The time cap.** If it has not landed `bump_auto_max_seconds` (4 hours) after it started, the
  controller withdraws it as `gerat emergency-` and then `gerat r-` would: the emergency batch ends
  (`emergency-ended`, actor `controller:bump-auto`), and the approval is withdrawn. A batch already
  landing (a passed attempt or a pending promotion) is left to land. The batch ref and the repair
  task's retained submissions are kept and named in the PR comment and the escalation. The
  controller sets `bump_auto_blocked`.
- **It is ended otherwise.** `gerat r-`, `gerat emergency-`, the queue ending its batch, or a
  push to the branch before the batch is built ends the attempt. Once inserted, the approved head is
  what lands; a later push does not change that. An approval whose emergency request is gone is
  withdrawn by the next pass (recorded first, retried until it succeeds), and the insertion passes
  never draw an automatic bump's approval into an ordinary batch meanwhile. Every such end sets
  `bump_auto_blocked`, except a textual conflict found when the batch is built
  (`conflicts-with-main`) before it held the head, which only waits for the gap.
- **It no longer applies.** Before it holds the head, the next pass withdraws it, without a block,
  when `main` already has its Mathlib pins (`pins-on-main`: someone landed the same bump) or when it
  moves `lean-toolchain` and `bump_auto_toolchain` was turned off (`toolchain-off`). A merge outside
  the queue (`landed-externally`) also ends it without a block.
- **An admin takes it over.** An admin's own `gerat r+` of the same head makes the approval an
  ordinary admin approval (`evidence.admin_reapproval`): the attempt ends (`taken-over`, no block),
  no time cap applies to it any more, and the automatic waiver no longer covers it; admission then
  treats it as any admin approval.

Every end except a landing posts a `:robot:` comment and an escalation (`bump-auto-withdrawn`,
`bump-auto-ended`, `bump-auto-emergency-withdrawn`, `bump-auto-lost`), which is a status alert and a
direct message when it sets the block; a landing is a direct message only. While
`bump_auto_blocked` is on, `status.alerts` says so. Turning `bump_auto_emergency` off stops new
attempts; one already in flight keeps its time cap.

`status.bump_auto` shows the switches, the window, the attempt in flight (`active`, with `cap_at`
and `held_at`), the last attempt (`last`) and why none is starting now (`waiting`).

**Turning it on** (repository admins; the settings endpoint checks admin permission):

```sh
uv run tauceti-queue settings set bump_auto_emergency true
```

`emergency_enabled` must already be on (it is in production). To let it land toolchain bumps too:
`uv run tauceti-queue settings set bump_auto_toolchain true`. **After a withdrawal**, look at the
PR and the kept refs, then resume with `uv run tauceti-queue settings set bump_auto_blocked false`.
To keep one bump PR out, label it `on-hold`; to stop altogether, set `bump_auto_emergency` to
`false`, and withdraw an attempt in flight with `gerat emergency-` (the controller then withdraws the
approval and blocks further attempts).

## Monitoring

Status (`/status`, schema `tauceti-queue.status/v1`) is the primary surface. The conditions from the
plan's "Production monitoring" stop the pipeline and page nothing; each becomes the first line of
`tauceti-queue status` and an entry in `status.conditions` with its start time and detail:

| Condition | Where it appears in status |
| --- | --- |
| stall on the head for longer than two stall intervals | `conditions[].condition = stall_over_two_intervals`; `stall.since`, `stall.phase`, `stall.silent_seconds`; the silent phase is marked in `head.ci.phases` with its last `updated_at` |
| inference hold older than an hour | `conditions[].condition = hold_over_one_hour`; `hold.since`, `hold.last_error` |
| a chain that fails validation twice for the same head | `conditions[].condition = chain_validation_repeated`; `head.batch`, the detail names the violation |
| a promotion that fails for a reason other than a canonical advance | `conditions[].condition = promotion_failed`; detail carries the GitHub response |
| divergence between the service's observation feed and its own records | `conditions[].condition = feed_divergence`; detail names the batch or member |

Also in status: the head's batch, base, tip, claim, CI run with `runner` and `host`, phase progress with
timestamps (`head.ci.phases`), the open batch's size and oldest member age (`open_batch`), approved
inputs waiting (`approved_waiting`), the pending task (`pending_task`), Bors's head awaited after the
cutover (`external_head`), approvals by source and the last poll (`approvals`), the service's running
revision and start time (`service.revision`, `service.started_at`), and the effective settings (`settings`).
"Which machine is this running on and is it moving" is answered by `head.ci.runner`, `head.ci.host` and
the newest `updated_at` among the phases; `tauceti-queue status` prints exactly these.

A reconciliation pass holds the controller lock, and `/status` waits at most two seconds for it
(`/healthz` and `/status/summary` half a second). `/status/summary` is the small subset the
monitoring publisher reads every few seconds (`schema`, `generated_at`, `canonical_sha`, `service`,
`settings`, `inference_hold`, the head's `id` and `stall`, `alerts`, `stuck_heads` and the snapshot
markers), without the tasks' diagnostics and the waiting inputs that make the full document
megabytes. When a pass runs longer, the endpoints answer with the snapshot the last
pass or operator action took, marked `snapshot: true` with its age in `stale_seconds`; a live read has
neither key. The feeds (`/repositories/1/active-batches`, `/repositories/1/candidates`) read the store
directly and never wait for the lock. A pass itself is bounded: insertion probes stop after
`insertion_probe_budget_seconds` and the outbox drain after `outbox_drain_budget_seconds` of wall time
(both 20 by default), the pass reports `insertion paused after N probes (budget)` or `outbox drain
paused with N entries pending (budget)` in `reasons`, and the next pass follows at once rather than
after the polling interval. A `stale_seconds` that keeps growing past the budgets plus the polling
interval means the loop is stuck in something unbudgeted (a git fetch, a GitHub call) and is worth a
look at the service log.

The journal report (`scripts/staging_journal_report.py`) runs daily and after every change against the
service's candidates feed and the Bors baseline window ([journal-report.md](journal-report.md)): landed
PRs per hour, head cycle time and its CI/repair split, repair rounds per landed head, repair time and
inference cost per task, shrink events, singleton builds (expected zero), claim collisions, PR waiting
age, inference holds and stall conditions, each beside its baseline value.

### Repair cache retention

Set `TAUCETI_QUEUE_CACHE_ROOT` identically for all colocated repair workers, for example
`/home/operator/TauCetiQueue-data/repair-shared`, and pass that path to
`services/queue/install-repair-cleanup.sh --cache-root PATH` along with every worker root.
Every batch has a pool root of its own under it, `batches/<batch id>` (decision 202 a), with its
`lake-cache`, Mathlib cache, download views and ownership lease: the build sandbox can write the
pool, so a pool shared across batches would let one batch's code feed another batch's final
verification. The colocated workers share a batch's pool when they work on the same batch, while
credentials/configuration, worktrees, logs and task checkpoints stay in their separate worker
roots. Without `TAUCETI_QUEUE_CACHE_ROOT` the batch pools are under the worker's own root. A new
batch pool starts empty and is filled only by the worker's fetches from the public and repair
caches and by the batch's own builds; `seeds.jsonl` beside the pool records the fetches into it for
the attestation: each repair-cache restore, and with candidate-writable dependencies (no
`TAUCETI_QUEUE_SEED_PACKAGES`) every fetch, Mathlib's `lake exe cache get` included, since such a
fetch runs code candidate code may have written. Publication refuses a stage left as a link and
copies any staged archive hard-linked into the pool, so the upload reads bytes no later build can
write. A parked batch tree built from another pool (the
shared pool before 202) is removed rather than adopted. Collection removes a batch's pool once the
batch is `landed` or `removed` and no attempt or publisher holds it, and trims live idle ones like
any other pool. The shared root's own `lake-cache` is used only by attempts bound before 202 and is
collected as before. Tasks persist
their selected cache root so a restart/configuration change cannot move an active attempt.
Publishers receive that exact root in their spec. Fetches use disposable per-fetch
views seeded by hardlinks to shared archives, then atomically transfer verified
metadata to the common pool; this isolates stock Lake's fixed download temporary
filenames without serializing downloads or builds. Views are removed on exit, and
idle retention also removes scratch directories left by crashed fetches.

The minute-by-minute cleanup timer migrates idle legacy pools into the common pool
using atomic hardlinks without overwriting existing destination names, then removes
the redundant private directories. Busy legacy attempts keep their old pools until
completion; migration retries automatically without changing admissions. The timer
also collects idle `lake-cache` pools.
Each pool retains at most two distinct snapshots per package from the last seven days,
within a total 32 GiB artifact budget (one budget for the shared pool). Active attempts
can temporarily exceed the budget; collection waits for their leases. Recent complete
dependency output records without revision maps share this budget. Successful local publication manifests count as
snapshots, including publications made before retention was deployed. If a snapshot
would exceed the budget, it is not retained; a future task can fetch it from the cache service.

Retention follows both compressed archives and every expanded native output facet,
removing obsolete output indexes and artifact aliases (including hardlinks). External
hardlinks remain valid; reported freed bytes count only final links. Diagnostic logs,
task checkpoints and source Git references remain available.

Worker attempts and background publishers hold a shared root cache lease; collection
takes it exclusively without waiting. Cleanup also runs before a new attempt
when its pool has no worktrees. Shared-pool collection requires all participating
attempts and publishers to be idle; it never interrupts them to enforce the budget.
Any remaining worktree, live local task claim or
recent publisher handoff also prevents collection, protecting older worker processes.
Unknown metadata or symlinks fail closed before any cache files are removed. Cleanup
prints per-pool retained bytes, removed artifacts/indexes and physically freed bytes.
The usual cleanup command without `--apply` previews the plan.

### Focused repair checks and worker verification

For warm `repair` and `prepare` attempts with worker audits enabled, the agent repairs
located findings and runs `.tauceti-repair/check-findings`. This helper compiles the
finding modules and the repair's source delta from the failing candidate, then runs
only the reported linters with the existing pinned native driver, or the pinned
ownership-only checker for duplicate declarations. It records its advisory scope and
timings in `tasks/<id>/logs/targeted-*/result.json`. Unavailable or unsupported checks
are reported explicitly; they do not authorize submission.

The agent can also run `.tauceti-repair/build <Module.Name> --dependents`. Its full-suite
helper is disabled in this mode: the worker owns the whole-library build, audits and
environment lint after the agent returns. Remaining failures go back to the agent as
diagnostics. Rebase/cold attempts and configurations without worker verification keep
their existing validation contract. No agent-reported or cached verdict replaces the
worker's final verification.

Verification records include wall-clock costs for tools setup, script materialization,
driver preparation, build, audits and lint. Existing `audit-import`, `audit-duplicates`
and `audit-axioms` timestamps are preserved as `logs/audit-phases.tsv` and summarized
in `logs/checks-timing.json` and the outcome's verification record. Incomplete intervals
are marked incomplete; missing telemetry never changes the checker verdict. Phase
records survive worktree collection, so further checker optimization can be guided by
measurements rather than inferred from one combined duration.

### Seed the repair cache from an operator's build

`tauceti-queue seed-outputs BUILD --batch N` publishes an operator's verified build (for example a
Mathlib bump lead's complete build of the fixed tree) to the repair cache under its commit and lists that
commit for batch N, so the batch's repair tasks and staging runs restore it (decision 298). It refuses,
publishing nothing, unless BUILD is a committed checkout (at `--revision` when given) with a
platform-independent layout, `lake build --no-build` passes there, the checkout is unchanged after
Lake writes the output map into a private cache, and every output and archive matches its trace or name
(`repair_outputs.damaged`). The upload is the repair publication's (`repair_upload.upload`, with the
`TAUCETI_REPAIR_CACHE_*` settings of the repair units), and the service records the seed under the
authenticated admin's login (`POST /admin/seed-outputs`, table `seeded_outputs`, journal
`outputs-seeded`). `--dry-run` checks and stages only. Each run writes `seed.json` and its logs to a new
directory under `~/TauCetiQueue-data/seeds/`. Seeded outputs never count toward an attestation: the
controller refuses any verification pool that restored a seeded revision (`_pool_problem`).

### Overlap repair publication with verification

With the default `TAUCETI_REPAIR_PUBLISH=after`, a green whole-library build freezes its
output map and archive hardlinks before the remaining audit/lint checks start. A normal
background publisher uploads the snapshot for `--rev=...` as stock `lake cache put-staged` would, skipping artifacts already in the bucket;
it does not depend on the live source tree or read a later checkout's Git revision.
This applies to worker verification, clean preparation and the rebase agent's full-build
helper. Snapshots require platform-independent root-package outputs and a fixed toolchain
name; unsupported layouts retain the existing late publisher.

Early publication does not pass an audit or authorize submission. Failed checks still
go back to repair, and staging starts immediately after adoption without waiting for
upload completion. An exact-revision early upload is reused; a changed revision, failed
upload or unavailable snapshot falls back to the existing after-submission path. Rebase
prompts ask agents to finalize fixups and message explanations before their full build,
so the snapshot names the revision eventually submitted.

Early logs and retained output manifests live in `tasks/<id>/logs/publications/<revision>/`.
Frozen payloads live in `worktrees/task-<id>-publish-<revision>` and are removed after upload.
They hold the same task/cache leases, and the existing terminal-task cleanup also removes
crashed publishers' snapshots. Cache retention follows successful early manifests.
The upload receives the key only in its own environment. There is no staging polling,
waiter or cross-service coordination. This gives uploads a head start; it does not
guarantee a hit if publication remains slower than verification and staging setup.

### Stream archives during the build

The whole-library builds that write an output map (worker verification, the streaming first build and
the parallel repair's final build) also upload each module's archive while they run
(`repair_stream_publish`). Lake packs a module's `<hash>.ltar` into the batch pool as soon as the module
is built, and one background thread uploads every archive written since the build started: a private
copy, hashed with Lake's own hash, sent only when the hash is its name, through the host's upload
record, a HEAD and a PUT, as publication does. Publication after the build then finds those archives in
the record and sends little more than the map. Archives are inert until a map names them, and the map
is still published only after a green build whose outputs all match their traces, so restores are
unchanged. The stream never fails or delays the build: one chunk in flight, the publisher's niceness,
errors logged to `tasks/<id>/logs/stream-publish.log`, and it gives up after five failed passes in a
row. `TAUCETI_REPAIR_STREAM_PUBLISH=off` turns it off.

The [mixed-source queue configuration](mixed-sources.md) adds an explicit,
default-disabled Forgejo input to the existing queue. It documents observation,
admission, trusted native reviews, CI roles and the serialized primary change.
