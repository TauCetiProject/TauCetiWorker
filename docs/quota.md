# Quota and pacing

The README covers the pacing rule and the controls. This page covers where the
usage numbers come from and how the pacer behaves at the edges.

## Credential sources

The pacer reads the credential files the official CLIs already maintain,
`~/.claude/.credentials.json` and `~/.codex/auth.json`, and queries each
provider's usage endpoint. It honors `$CLAUDE_CONFIG_DIR`, so switching between
a personal and a work Claude account is paced correctly.

Reading quota never sends a model request. `tauceti status`, the dashboard, and an auto selection
that lands on Codex make no model request at all.

## Sharing Claude usage and backing off

Workers using the same Claude credential source share usage observations, a fetch
lock, and rate-limit cooldowns under `<claude-config>/.tauceti-quota/usage/`.
Isolated workers follow their credential-source marker back to that same location,
including across projects and checkouts. This is built into Tau Ceti and requires
no external usage script, service, or account setup. Different credential-source
directories remain independent; this does not coordinate across machines.
If the credential directory is read-only, as in the Docker deployment, the shared
worker-state root holds these records instead. This fallback is shared within the
project's state root, rather than across separate project volumes. Credentials
need no write access.

A loop refresh reuses headroom measured less than 20 minutes ago. A pace-blocked
reading is refreshed when its expected recovery time arrives. The lock allows
only one worker to fetch; other workers use its result, or return a recent reading
immediately while a sibling refreshes it. Once an old refusal reaches its recovery
time, callers wait for that shared refresh instead of returning the old refusal.
During a transient network failure or usage-endpoint HTTP 429, a still-valid
reading can supply headroom for up to one hour. Samples never survive a quota
window reset or cross to a different credential. Pacing uses the sample's original
observation time, so an old over-budget reading cannot become permission to run
merely because time passed. Actual provider limits still apply to model sessions.

An HTTP 429 throttles the usage endpoint; it does not by itself mean the model
quota is exhausted. All workers sharing that source honor its finite `Retry-After`
up to 24 hours for the same credential or a verified account identity. Invalid or larger values are logged
and ignored so corrupt data cannot park unattended workers indefinitely.
Without that header, transient HTTP and connection failures use shared
exponential backoff with jitter up to fifteen minutes. A successful usage read
clears that backoff. The loop wakes at a cooldown's deadline, rounded up to the
next second, rather than adding another full poll interval. It revisits long
waits hourly without making an early HTTP request.

When the only account identity is a credential-source path, a changed token may
represent a different account. Its inherited cooldown is limited to fifteen
minutes from the original refusal, allowing fresh discovery without a token-change
request storm. The original credential still honors its complete server deadline.

Without a usable reading, normally paced workers wait for telemetry. An explicit
`--agent claude --ignore-quota` or `--agent codex --ignore-quota` may attempt useful
work through a transient telemetry outage: HTTP 408, 429, 500, 502, 503, 504, 529,
or a connection failure. This does not invent a quota value or make an expired
positive sample usable. Known exhausted windows remain blocking until they reset,
even after the sample's ordinary TTL, scoped to the credential that supplied them.
A changed credential may represent a different account and cannot inherit another
credential's quota observation. HTTP 401 credential rejections remain blocking for
that token until a successful usage response; a new token has its own identity.
An HTTP 403 does not establish a durable authentication verdict without evidence
distinguishing an edge challenge. A still-valid cached reading can supply headroom;
otherwise it blocks launches. Its `Retry-After` is honored for that credential,
without preventing a newly selected credential from recovering.
Missing credentials, malformed responses, and other HTTP errors still block.
Actual model refusals stop the round and use the loop's existing escalating
backoff. A subscription-limit refusal from an authoring agent also records a
bounded fifteen-minute retry against its frozen launch credential. It expires
automatically, clears on a successful usage read, and cannot block a newly selected
credential. A subscription refusal never consumes a PR's infrastructure-refund
allowance. A review-engine provider refusal posts nothing and does not charge the
PR's review-error budget.

Loop-launched operational audit recovery retains its exemption from soft pacing,
including when its Codex recovery provider differs from the audit provider.
This allows retained audit work to repair itself without an additional burn-curve
wait. Known hard blocks and normally paced telemetry requirements still apply.

Actual usage HTTP attempts are recorded separately from cached status reads under
`<worker-state-root>/quota-requests/requests.jsonl`. Each attempt has a `request`
record and, if it completes, a matching `response` record. Fields include worker,
provider, timestamps, duration, HTTP status, raw and parsed `Retry-After`, server
request ID, and cache age. No request headers, response bodies, or tokens are
recorded. One active file and two backups retain about 6 MiB. Recording is best
effort: a busy lock or unavailable disk never prevents a request or launch.
These are TauCeti's records only; they do not count other clients' requests or
integrate with external usage scripts or services.

## Local checks during quota waits

Subscription loops check local credential and TauCeti usage records every 25
seconds during a quota wait. They can notice a changed file-backed credential or
a new shared Claude observation without waiting out an old, hour-long sleep.
An early network attempt can be staggered by up to five seconds; cached recovery
has no additional delay. These local checks make no HTTP requests, run no
subprocesses, acquire no fetch locks, and do not renew or mirror credentials.
They use existing TauCeti-owned records, including the read-only-mount fallback;
they do not coordinate with personal usage tools.

An early wake returns through normal provider selection and launch checks.
Each provider retains its own scheduled refresh deadline: a Claude change does
not refresh an unchanged Codex provider, even when Codex's cache has expired.
Repeated local updates cannot postpone the original normal recheck. A newly
applicable earlier cooldown expiry is also checked without needing another file
change. Actual HTTP retries still honor the current identity's persisted
cooldowns. Extra early attempts are bounded within the wait; ordinary due
refreshes and authorized launches remain unaffected.

Observation errors retain the normal scheduled retry. Isolated workers observe
their canonical credential source and use the existing mirror synchronization
when selection resumes. Keychain-only changes on macOS are discovered at the
normal credential lookup, avoiding additional Keychain prompts or subprocess
polling. Custom `--quota-cmd` commands retain their existing schedule.

Runtime status keeps `next_action_at` as the normal quota recheck, with the local
check cadence in `quota_local_check_seconds` and that recheck deadline in
`quota_refresh_at`. Local checks do not write status or log a heartbeat on every
tick. GitHub quota waits and no-progress backoff retain their separate schedules.

## A login refreshed while a round is running

An isolated worker's agent holds a copy of the access token without the refresh token. When your
own `claude` refreshes the login, about every eight hours, the old token is revoked and a running
agent's next request fails with HTTP 401 (`OAuth token revoked`). The worker then copies the new
token into its home and resumes the same Claude session in the same checkout, so the round keeps
its context and its uncommitted edits. The log says `its login was replaced mid-round; resuming
session ...`.

It resumes only when the credential file holds a token the round has not used yet, waiting up to 30
seconds for one, and at most three times a round. If the login itself is bad, the round fails with
the 401 as before. This covers host rounds that read the credential file. It does not cover Bubble
rounds, whose agent works on a copy inside its container, macOS, where the login is in the Keychain,
or an agent using `CLAUDE_CODE_OAUTH_TOKEN` or API billing.

On an unattended host, a setup-token avoids the interruption altogether; see
[Agents on a setup-token](#agents-on-a-setup-token-a-separate-usage-login).

## Keeping the Claude token alive: `--auto-refresh`

By default the worker never rotates a refresh token. When the Claude access token
expires it reports Claude unavailable, and your next `claude` run renews it. That
is fine at a keyboard and fatal unattended: `work --loop` will sit at
`claude usage HTTP 401 (access token expired or rejected; log in again)` until
someone intervenes.

`tauceti work --loop --auto-refresh` (or `$TAUCETI_AUTO_REFRESH=1`) lets the
worker renew the token itself once it is within 90 minutes of expiry.

**Only turn it on when nothing else uses that credential file.** Claude and Codex
issue single-use refresh tokens: exchanging one retires it and returns a
replacement. TauCeti serializes its own processes on the host, but it cannot
serialize an interactive `claude` sharing `~/.claude/.credentials.json`, a second
refresher, or a copy of the credential on another machine — a rotation here logs
any of those out. The shape this is meant for is a worker running as its own
user, with its own Claude account nobody signs into interactively;
`$CLAUDE_CONFIG_DIR` gives the same separation on a shared login. On macOS the
flag does nothing: the Keychain is the store, and the section below applies
instead.

When it is on: it renews the file the operator owns, never a worker's stripped
mirror, and it never touches a credential carrying no refresh token, so the
Docker deployment's dedicated refresher stays the single writer there. Rotations
are rate-limited by markers beside the credential, shared across every worker on
the host. Only the paths about to run something renew — the loop pacing towards a
round, a round resolving the model it will launch, and the launch stage. Reading
commands stay reads: `tauceti status` and the dashboard report an expired token
rather than rotating it behind you.

## Keeping the Codex token alive: `$TAUCETI_CODEX_AUTO_REFRESH`

The Codex CLI renews its login only while it runs, and the pacer reads usage
before launching it, so an expired access token parks the worker at
`codex token expired; refresh left to the operator`. `--auto-refresh` does not
change that. Codex renewal has its own opt-in, `TAUCETI_CODEX_AUTO_REFRESH=1`,
because nothing serializes the token exchange between the worker and the Codex
CLI. Codex rereads `auth.json` before it refreshes and after a 401, so a renewal
the worker has already saved is picked up; but when both start an exchange with
the same single-use refresh token, the second is refused as a reused token and
that side needs the new file reread, or a fresh `codex login`, before it works
again. Neither TauCeti's lock nor Codex's own locks cover the exchange. Setting
the variable asserts that the worker is the only process that ever renews that
`auth.json`: no interactive `codex`, no second refresher, and no copy of the
file on another machine. Give the worker its own `$CODEX_HOME` and Codex login
nobody signs into interactively. For a managed worker, set it in the worker's
`env` table in `workers.toml`:

```toml
[[workers]]
id = "worker2"
agent = "codex"
env = { TAUCETI_CODEX_AUTO_REFRESH = "1" }
```

A worker started by hand takes it from its environment:
`TAUCETI_CODEX_AUTO_REFRESH=1 tauceti work --loop`.

`0` or unset leaves it off; any other value stops the worker at startup.

With it on, the worker renews the operator's `~/.codex/auth.json` once the
access token, which lasts about ten days, is within two days of expiry, or when
the usage endpoint answers 401. It runs on macOS too, where Codex also keeps a
file. It leaves the file alone unless `cli_auth_credentials_store` resolves to
`file` both for the worker's own Codex directory and for the one that holds that
`auth.json`, counting `/etc/codex/config.toml`, the requirements files in
`/etc/codex` and any managed `com.openai.codex` preference as Codex does. It also
leaves it alone when a project `.codex/config.toml` sets another store (or cannot
be read) in any directory the worker starts Codex from, or in any parent of one:
the checkout, the state directory and the progress-writer and overlap-scan
directories inside it, and the temporary directory. A stop signal that arrives
between the wait for TauCeti's refresh lock and the save takes effect once the
new token is saved; the wait is capped at 20 seconds, after which the poll gives
up and the next one retries. A symlinked `auth.json` is renewed at its target, so
the link survives; a hard-linked one, or one that is also the
`$TAUCETI_REFRESH_MIRROR`, is left alone. The marker,
placeholder and caller rules of the Claude section above apply unchanged.

Two more sources can set the store: a workspace's cloud policy, which Codex
fetches for business, education and enterprise plans, and a `config_server`
enrolled in a requirements file in `/etc/codex` (directly or through a
`[gateway]` table), which applies to any plan. Either can supply a default below
the user's `config.toml` or a requirement above it, and the worker cannot read
them, so whatever the user's `config.toml` says, the worker renews only plans
that Codex fetches no cloud policy for, plus any named in
`$TAUCETI_CODEX_REFRESH_PLANS`, and nothing at all while a configuration server
is enrolled. The variable is a comma-separated list of plan names exactly as
Codex's tokens carry them, such as `edu_pro`. It is unset by default and changes
only the plan rule: it widens what the opt-in renews and does nothing without
`TAUCETI_CODEX_AUTO_REFRESH=1`. A malformed value stops the worker at startup.
Set it per worker through the `env` table in `workers.toml`.

Naming a plan asserts that your workspace's policy leaves Codex on the file store
for this login, which `codex doctor` on the worker's host reports as the auth
storage mode. If the policy defaults the store to the keyring, Codex keeps the
login there, under a key derived from the Codex directory, and deletes
`auth.json` whenever it saves to it. Renewing a leftover file is then usually
just wasted: Codex never reads it, or the exchange fails because its refresh
token was already spent. It
logs you out only when the leftover file and the keyring hold the same refresh
token, for example after a failed delete or a restored copy: the exchange retires
the keyring's token, and that login needs `codex login` again.

## Agents on a setup-token: a separate usage login

A `claude setup-token` token lasts a year and never rotates, which suits an
unattended worker, but it carries the inference scope only: the usage endpoint
refuses it with HTTP 403, so a worker whose only credential is that token has no
usage reading and starts no Claude work.

`TAUCETI_CLAUDE_USAGE_CREDENTIALS` names a second credential for the same
account, from an ordinary `claude` sign-in: either a Claude config directory or
the credentials file itself. With it set, the pacer, `tauceti status` and the
dashboard read Claude usage with that login, and `tauceti doctor` shows it as
`claude usage`. Agents never receive it. They keep launching from
`$CLAUDE_CONFIG_DIR`, whose `.credentials.json` holds the setup-token as
`claudeAiOauth.accessToken` (with its `expiresAt` and `scopes`, and no
`refreshToken`), and that file is mirrored into isolated workers as before.

```toml
[[workers]]
id = "worker1"
agent = "claude"
auto_refresh = true
env = { CLAUDE_CONFIG_DIR = "/srv/claude/token", TAUCETI_CLAUDE_USAGE_CREDENTIALS = "/srv/claude/usage" }
```

Both values are paths, so the `env` table holds no secret. The usage path is
expanded and made absolute before isolation changes `HOME`; a directory is pinned
to its `.credentials.json` file. It must be a separate file from both the agents'
credential and its original source: identical paths, symlinks and hardlinks are
refused before usage reads or refreshes. Matching access or refresh tokens in
the available agent files also reject a copied login. This cannot detect an
export copied from a macOS Keychain: exclusive refresh ownership remains an
operator assertion, and no new Keychain secret read is performed. Agents do not receive the usage-path
environment variable.

The two credentials must belong to the same account. When both files expose
comparable local account IDs or email addresses, a mismatch is refused without
printing their values. Opaque setup tokens usually have no comparable identity;
in that case the operator asserts that both logins name the same account.
`tauceti doctor` distinguishes that assertion from corroborating local fields.
No provider identity probe is performed.

The usage login's
access token is short-lived. `--auto-refresh` renews it under the rules of the
previous section and then rotates only this file, never the agents' credential;
without the flag something else has to keep the login current. The login is a
plain file on every platform: on macOS the Keychain is not consulted for it and
`--auto-refresh` applies to it. It must not be a copy of a login that another
`claude` also uses.

On macOS the variable also makes the token file the agents' credential for the
worker, as it is elsewhere: the file is mirrored into isolated workers, and a
bubble round is seeded from it, so the worker reads no Claude credential from the
Keychain. The native CLI can also consult directory-specific OAuth and legacy
managed API-key items. Before a host file launch, Worker checks metadata for both
`Claude Code-credentials-<hash>` and `Claude Code-<hash>` and refuses a found or
unknown result; each read is bounded to five seconds and never asks for a password
or unlock. Claude Code 2.1.329 hashes the NFC-normalized exported config string,
without resolving aliases. The token directory and isolated Worker copy must
have neither item. `CLAUDE_SECURESTORAGE_CONFIG_DIR` (including an empty override)
is unsupported for explicit host file routes on macOS because it can select a
different credential store. The selected host config directory must also
have no saved Console `primaryApiKey` in `.config.json` or `.claude.json`; Worker
refuses either candidate instead of risking a fallback to API billing. With no
config directory set, the legacy global file is `~/.claude.json`. These checks
support the production OAuth configuration; custom/staging OAuth stores are not
covered by this route. Private copied reviewers drop that override and do not query
the host Keychain; cache-only status reads also avoid metadata subprocesses.
See [the native acceptance packet](macOS-setup-token-acceptance.md) for the tested
versions and outstanding real replacement/usage-login limitations. Local
`claude auth status` reports source presence even for a garbage token; it does
not establish authentication or same-account identity. Off macOS none of these
checks run.

Workers naming the same usage login share its observations, fetch lock and
cooldowns under `<usage login directory>/.tauceti-quota/usage/`, exactly as
workers sharing a credential source do. Model-limit refusals are recorded against
the usage login too, so the two credentials must belong to one account.

The variable must also be set in the environment running `status`, `doctor` or
the dashboard; these commands do not load a worker's `env` table. Claude subscription Review phases
pass `--require-claude-config-file` to the Review runtime, which validates the
agent file and uses an access-only copy in a private reviewer home. An older
explicitly pinned `TAUCETI_REVIEW_REF` or `TAUCETI_REVIEW_ENGINE_DIR` refuses the
unknown flag before inference instead of silently choosing another login.

Status and dashboard readings describe host credential inspection; they do not
certify every possible agent phase. `work` chooses the strictest credential route
for its selected phases and repeats the credential check when selecting work.
The usage login says nothing about the agents' own token, so on this configured
file route the worker also reads that file before Claude work starts, without a request: a
missing file, or a token past its `expiresAt` with no refresh token, makes Claude
unavailable whatever the usage login reports. With `CLAUDE_CODE_OAUTH_TOKEN` set
the file is not checked: host agents inherit that variable and authenticate with
it instead. The file is still checked when the worker's phases include one whose
agent is given the file and not the variable: `review`, whose rubric reviewers
run in a clean home seeded with the file; any Bubble-eligible phase under
`--bubble` (`progress` and `overlap-scan` stay on the host); and
`security-audit`, whose agent runs in a private home with a copy of the file
stripped of its refresh token. These agents work on a copy, so a renewal they
make is not kept: for them an expired token blocks even when the file holds a
refresh token, and something other than the worker has to keep that login
current, since `--auto-refresh` renews only the usage login.

## macOS and the login Keychain

On macOS, Claude Code keeps its credentials in the login Keychain rather than in
a file. The pacer reads them from the Keychain, read-only. It never refreshes
the Keychain, because that would log out your interactive `claude`. So on token
expiry it simply reports Claude unavailable for the cycle, and your next `claude`
run refreshes the Keychain so the pacer can read it again. `--auto-refresh` does
nothing here, so that run is the only way back.

A locked Keychain, which is what you get headless or over SSH, reports
unavailable with a hint to `security unlock-keychain` first.

Bubble uses the credential file directly where Claude stores credentials in a
file; on macOS it receives the Keychain credential through the private handoff
described in [the sandbox notes](sandbox.md).

## Reading Claude's two windows

Claude's session and weekly windows reset on separate clocks, so they are read
independently and neither is inferred from the other. Each window's raw state is
kept before any pacing is applied.

The structured `limits` array is authoritative for each window. Legacy flat keys
are used only when `limits` omits that window; they cannot override a structured
entry.

A missing window or invalid data, such as an unreadable reset timestamp or
non-numeric usage, stops the provider and reports the specific problem:

```
weekly limit missing from usage response
session reset timestamp invalid
```

rather than a generic "usage unknown". An unreadable constraint is not the same
as no constraint.

## Idle quota windows

A recognized idle window, such as `five_hour: null`, permits ordinary useful work
when the other limits permit it. No dummy initialization turn, reservation ledger,
or wait for active usage telemetry is needed. Status says `no active window
reported`; it does not invent usage or a reset clock. Missing and malformed
constraints still block. An idle weekly record has no measured weekly pace.

The existing startup-spend policy remains: a deliberately zero-spend opening
interval, such as `--pace 0:0,90:0,100:95`, blocks idle first use. The default curve
permits it. Active sibling windows retain normal pacing and explicit overrides.

Valid active/idle observations share the existing cache and twenty-minute refresh
cadence, with the one-hour TTL and earliest original active reset as expiry bounds.
An old active observation expires at its reset even if a newer read would call
that clock idle. Cached observations retain their original pacing verdict; time
alone cannot turn an old over-pace reading into permission. A cached idle sample
may permit several workers to run before the next normal refresh, as cached active
headroom can lag actual spend. There is no one-request allowance or account permit.

Actual model-limit refusals use the existing bounded retry (up to fifteen minutes).
A usage HTTP 200, idle or active, cannot clear that refusal; its retry expires
automatically without requiring positive telemetry. Credential rejection and
recovery remain separate. Old bootstrap records are ignored and need no cleanup.
Observation commands and rounds with no eligible work make no model requests.

## Antigravity (`agy`) quota groups

`--agent agy` paces against `agy -p /usage`. Antigravity reports quota per
model group ("Gemini Models", and "Claude and GPT models"), each with a
five-hour and a weekly limit. The pacer reads the group of the authoring model
(`--author-model`, `TAUCETI_AUTHORING_AGY_MODEL`, or the default) and the group
of the review model (`TAUCETI_REVIEW_AGY_MODEL`, or the default). When the two
models sit in different groups, both groups must have room, because the pacer
decides before the round knows whether it will author or review. Unopened
Antigravity buckets report `remaining_fraction: 1` with `reset_time` a full
window away rather than `null`, which Tau Ceti treats as an idle window
(subject to the curve's opening policy, matching Claude). A quota
refusal from agy (Google's `RESOURCE_EXHAUSTED`, or "quota exceeded") is not
charged to the PR and starts the same bounded model-refusal retry as Claude's
and Codex's.

The probe runs in the worker's state directory, so `agy` never indexes the
caller's working directory. An isolated worker home that still has no
`antigravity-oauth-token` after seeding (from the source home's token file,
or from the OS keyring entry for service `gemini`, username `antigravity`
or, for the unified sign-in of agy 1.6, `antigravity-unified` (tried first
when the source home has `~/.gemini/antigravity-unified-session`), including the
`go-keyring-base64:` and `go-keyring-encoded:` values `agy` writes to the
macOS Keychain) reports
`agy authentication required` without running the probe, because `agy` print
mode would otherwise open a browser sign-in and block until its timeout. The
same applies to an empty or unreadable token file. Nothing is recorded for this
verdict, so the next probe retries seeding: a keyring that was briefly
unavailable recovers without a new sign-in.

## Why "strictly under"

A provider is available while `used%` is strictly under the budget for the
elapsed fraction of the window. Strictly, because the request being decided
costs something: sitting exactly on the budget
(`session at budget (20% elapsed: used 50% = 50% pace budget)`) is a pause, not a green light.

If usage cannot be read at all, the provider is treated as unavailable rather
than assumed free.

### macOS file-route checks

With a separate usage login, use a dedicated agent `CLAUDE_CONFIG_DIR` with no Claude sign-in
Keychain entry for that directory. Before a host CLI launch that uses the file, the worker checks item metadata without retrieving the
password or unlocking/deleting any Keychain item. Cache-only observations do not poll the Keychain;
private reviewer/container launches validate the access-only copy rather than querying the host login. A matching entry or an unavailable check
blocks the file route; choose a fresh dedicated directory rather than deleting an operator's
login. Native CLI acceptance must verify the directory-service convention for the tested
Claude version. The usage login is never a fallback inference credential.
