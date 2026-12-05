# Inside the sandbox

`tauceti work --bubble` runs code and review agents inside a
[Bubble](https://github.com/kim-em/bubble) container instead of on the host.
Progress-report rounds always run on the host. This page describes what the
container boundary enforces; the README covers when to use it.

Code-writing rounds are currently refused in Bubble: their bootstrap would unpack
a private Mathlib build and build TauCeti inside the container, while a host keeps
one shared, read-only copy of each. They run again once Bubble containers see those
shared views. Review rounds are unaffected: they only read a host-wide, read-only
Mathlib source snapshot.

## What happens in the container

The outer worker surveys GitHub, selects a task, and coordinates claims from the
host. Once it selects a Bubble-eligible task, the task checkout, the agent, and
the agent's git and gh commands run inside the container. Code-writing rounds
also run their cache downloads and advisory `lake build` there.

- GitHub traffic goes through Bubble's auth proxy. It permits access to
  `TauCetiProject/TauCeti` and, for authoring and fixes, git push access to the
  configured fork. Other repository access is rejected by the proxy. Your `gh`
  token never enters the container.
- Only the one credential the agent needs is seeded. The other models'
  credentials, and all of your host config (`CLAUDE.md`, skills), stay out.
- Review runs the `tauceti-review` engine inside the container too, offline. The
  engine, the roadmap, and the review store are mounted in, and it runs on the
  image's `python3` with no PyPI or cross-repo fetch. The only traffic crossing
  the proxy is the TauCeti clone, the PR API, and the scoreboard post.

That isolation matters most for review, where the agent reads untrusted PRs.

## Multiple GitHub accounts

`--github-account LOGIN --bubble` requires the companion account-aware Bubble
CLI and auth proxy. TauCeti checks the CLI flag and the daemon's advertised
`github-account` capability before starting a model, and passes the login and
commit attribution to `bubble open`. The proxy binds each container's scoped
token to its own selected GitHub credential; the raw credential stays in the
host's private registry and is removed when that container's token is revoked.
Different containers can therefore use different accounts concurrently.

An older Bubble installation rejects this combination. Update to an
account-aware build and restart its proxy with `bubble gh proxy start`.
Restart the worker after replacing a GitHub credential; the proxy never
refreshes a selected container through another account's active login.

## Lake caches

Before the work agent starts, a host coding round attaches the host's shared Mathlib
(sources and the builds of Mathlib and its dependencies; see
[shared-mathlib.md](shared-mathlib.md)) and fetches TauCeti's own main-built outputs with
`lake cache get`. It does this after selecting the target branch, using the anonymous public
service at `cache.taucetiproject.org` and a private per-worker artifact store. Bubble rounds
still fetch Mathlib's prebuilt outputs with `lake exe cache get` inside the container. Lake searches up to 100 revisions for a published
build; `LAKE_CACHE_MAX_REVS` overrides that limit (`0` searches the complete history).
The build restores matching artifacts and compiles changed modules and their
affected dependents. Progress-writing and review jobs do not need this bootstrap.

For PR branches the worker also fetches artifacts from current `origin/main`,
searching its history for a published build. This primes the store for rebases,
including ones that change the Lean toolchain. The worker uses its own temporary `LAKE_CONFIG` during host coding rounds,
replacing the operator’s Lake service configuration for that invocation. The public
service stays configured throughout the agent invocation; after changing Git history, dependencies or
repairing a malformed workspace, the agent is instructed to fetch both caches again.

Host downloads retry once. They have no wall-clock deadline of their own: Lake's HTTP timeouts
cover a hung connection, waits for another round's cache entry last until that round releases it,
and only the round's hard cap (`TAUCETI_ROUND_TIMEOUT`) bounds the bootstrap. A transport, publication or partial-download failure stops the round
before the agent starts and never consumes a PR's attempt budget or its bounded
provider-refund allowance. Missing published main outputs also stop the round
rather than compiling the whole library. Workspace, dependency revision and invalid-toolchain errors reach the
repair agent; transport errors wrapped by a dependency failure still stop the round. An explicit false value for `LAKE_ARTIFACT_CACHE` opts out of
TauCeti artifact caching and downloads. The detailed fetch log is in
`logs/<worker>/build-cache-<timestamp>.log`.

Bubble also runs an advisory `lake build` after fetching both caches. A red tree
still reaches the repair agent.

Bubble routes both download-only caches through its host-global proxy, so
TauCeti's public R2 host is never reachable from inside the container. The exact
revision and content-addressed GET routes are shared across rounds; containers
cannot select another origin or upload, and their writable Lake views are
discarded when the container is popped.

## Requirements

Bubble needs a working [Incus](https://linuxcontainers.org/incus/) runtime.
Kiro rounds require Bubble 0.7.31 or newer; existing agents require 0.7.30.
Real sandbox rounds need a stable
installed executable because Bubble owns a host-global auth daemon. For dry-run
capability checks only, `tauceti` can fetch it with `uvx`. `tauceti doctor`
reports whether the Bubble and Incus executables are present; the round preflight
checks the Bubble version and capabilities. `TAUCETI_BUBBLE` overrides the
executable, and `TAUCETI_BUBBLE_HOME` overrides the private Bubble home.

### Restricted Incus projects

A user in the `incus` group is served by `incus-user` and gets a restricted
project of their own, without the root-equivalent access `incus-admin` grants.
Such a project accepts a disk device only when its source lies under the
project's allowed paths (the user's home directory, for a project `incus-user`
creates) and is reached without crossing an absolute symlink. On Linux the worker hands
Bubble every explicit mount by its resolved host path, so the roadmap and review-engine
checkouts, which are links into the shared repository store, arrive as the
snapshots they point to. Container paths and read/write modes are preserved.
Darwin host paths keep their original spelling because resolving `/tmp` or
`/var` to `/private` paths may change what the Colima VM can access.

What the worker mounts must itself sit under an allowed path: its state and
data directories, the Python environment it is installed in,
`TAUCETI_GITHUB_SHARED_DIR`, `TAUCETI_SHARED_REPOSITORIES_DIR` and a
`TAUCETI_REVIEW_ENGINE_DIR` checkout. With
`TAUCETI_VERIFY_HELPER=1`, set `TAUCETI_VERIFY_CACHE_DIR` as well, because its
default is under `/tmp`.

The worker changes no ownership or permissions for the container. Connecting
the container to the project's bridge and mapping the host user onto the
container's `user`, so that private files mounted from the host stay readable
inside, are Bubble's part.

## OpenRouter agents

`--agent deepseek|minimax` runs in the bubble too. The image ships
[`pi`](https://github.com/badlogic/pi-mono) and allows openrouter.ai egress
([kim-em/bubble#299](https://github.com/kim-em/bubble/pull/299)), and
`OPENROUTER_API_KEY` is staged read-only into the container.

## Kiro

`--agent kiro` is available in Bubble with the same exact-model entitlement
check as host mode. Bubble installs the checksum-pinned native Kiro CLI and
allows only Kiro's documented authentication, runtime, management, telemetry,
and download domains. TauCeti snapshots either the selected `KIRO_API_KEY` or
the browser-login SQLite database into the read-only round mount; Kiro receives
a private, writable copy inside the disposable container. Other provider
credentials do not cross the boundary.

## Antigravity (`agy`)

`--agent agy` runs in Bubble too, with the same exact-model access check as
host mode. TauCeti mounts the host Linux ELF `agy` binary read-only into the
container and allowlists only Antigravity's three Cloud Code / Jetski
inference endpoints (`daily-cloudcode-pa.googleapis.com`,
`cloudcode-pa.googleapis.com`, `jetski-webchannel.googleapis.com`) with
`--allow-domain`. Neither `oauth2.googleapis.com` nor `www.googleapis.com`,
nor host D-Bus sockets, personal conversations, or other providers' credentials
enter the container.

On Linux, the operator's real OAuth token stays strictly in host memory: a
host-side Unix-socket proxy terminates TLS for `CONNECT oauth2.googleapis.com:443`
using an ephemeral per-round CA (private keys deleted from disk immediately
after loading), validates a per-round placeholder `refresh_token`, substitutes
the real `refresh_token` on the host, and returns only short-lived access
tokens. It also handles strictly read-only `GET /oauth2/v2/userinfo` calls on
`www.googleapis.com:443` for `agy`'s eligibility check while rejecting all other
`www.googleapis.com` endpoints (including Drive uploads). On macOS and other
non-Linux hosts (where virtio-fs cannot pass Unix sockets into the VM), the
host keeps the same `refresh_token` and `/token` + `userinfo` policy in memory
and serves it over a per-round file-mailbox RPC (`inbox:rw` and `outbox:ro`)
paired with an in-container ephemeral-CA TLS bridge, deleting transient
access-token replies immediately after delivery. Neither `refresh_token` nor
allowlist entries for `oauth2.googleapis.com` or `www.googleapis.com` enter the
container on any platform.
For authoring sessions, a `PreToolUse` hook (`agy_oauth_proxy.py scrub-hook`)
strips proxy and CA environment variables from child commands (`lake`, `curl`,
etc.), while Bubble reviews rely on `TauCetiReview`'s kernel Landlock +
seccomp-BPF `PreToolUse` sandbox when `TAUCETI_AGY_DISABLE_INNER_SANDBOX=1`.

## macOS Claude credentials

On macOS, Claude Code keeps its credentials in the login Keychain rather than in
a file, but bubble seeds the in-container `claude` from a `.credentials.json`.
So `tauceti` copies the current credential out of the Keychain into a private,
transient config directory used only by the bubble subprocess. The Keychain is
read, never written; the first round unlocks it interactively if it is locked.
The directory is removed after the bubble exits, or before the next round if the
worker was hard-killed. Your `$CLAUDE_CONFIG_DIR` (or `~/.claude`) is never
created or overwritten.

A worker with a [usage login](quota.md#agents-on-a-setup-token-a-separate-usage-login)
runs its agents on the token file in `$CLAUDE_CONFIG_DIR`. Its bubble rounds are
seeded from that file through the same private directory, and the Keychain is
not read.

Worker versions before this private handoff may already have left a
`.credentials.json` snapshot in your configured Claude directory. This version
does not delete that file because it may be operator-owned. If host subscription
reviews fail with a 401 while an interactive `claude` still works, move that old
file aside once so the review can fall back to the live Keychain. A headless
worker whose Keychain cannot be unlocked still needs a file fallback: point
`CLAUDE_CONFIG_DIR` at a dedicated directory holding a current
`.credentials.json` instead of moving away its only credential source.

## Claude API billing

With `--claude-billing api`, Bubble receives a private read-only API key file
and a Claude shim. The host bridge controls admission and records costs through
a read-write requests/receipts mount and a separate read-only replies/heartbeat
mount. The host shim, host key file, and budget ledger are not mounted. Subscription
credentials are not seeded. Keys are removed after the round and on normal
signal cleanup. SIGKILL may leave private staging files requiring cleanup, as
with other abruptly interrupted filesystem work.

The same shim intercepts review-engine Claude calls even when the engine
constructs a clean subprocess environment. The review engine runs in API
authentication mode. Local grants never terminate an admitted session.
Costs reported inside the sandbox are self-reported accounting estimates. The
mailbox prevents access to host credential files and the ledger; it is not an
independent attestation of the container's spending. After a crash, use
`tauceti budget --recover --note TEXT` to recover durable receipts and remove
stale keys for recorded sessions.
