# Bump pushes through the queue App

Fleet accounts such as `tauceti-ai-for-science` have triage on TauCeti, so they cannot push the
`bump-mathlib/*` branches that `update.yml` opens as the review bot. The queue service pushes their
repairs instead, with its GitHub App, after checking that the update is a narrow, fast-forward
repair of a bump PR. No fleet account gains write access.

## Flow

1. A worker with `TAUCETI_BUMP_PUSH_SERVICE=<queue URL>` and no push access to TauCeti tends automatic
   bump PRs (bot author, head on TauCeti, `bump-mathlib/` branch) in the bump, rebase, fix and
   fix-ci stages (`tauceti_worker/survey.py`). Other bot PRs, such as lint repairs, still need push
   access.
2. Its branch claim (`round.Claims.begin_branch_work`) exports the routing variables of
   `tauceti_worker/bump_push.py`: the service, the worker's own fork, the PR and the repository. A
   worker whose fork cannot be resolved, or is not owned by the worker's own login (an
   organisation's `TAUCETI_FORK`), declines the PR before any agent runs. The round's prompt then
   tells the agent to merge main rather than rebase and to leave every file outside `TauCeti/` alone.
3. The agent pushes with `git-safe-push` as always. With the routing variables set, the wrapper
   pushes the commit to `tauceti-bump-push/<pr>` on the worker's fork and sends `POST /bump-push`
   with the worker's GitHub token as the bearer (through curl's configuration on stdin):
   `{repository, pr, ref, expected, tip, source_repository, source_ref}`.
4. The service (`tauceti_queue/bump_push.py`) checks the request and pushes. Its answer keeps the
   wrapper's exit codes: 200 pushed (0), 409 stale (78), 400, 403, 404 and 422 refused (79), 401
   (77), anything else uncertain (1, reconciled before a replay).

## What the service checks

- The bearer's login is in `bump_push_logins` (queue configuration; empty turns the route off), and
  `source_repository` belongs to that login.
- The branch is `bump-mathlib/*`, and the PR, read fresh with the App, is open, not a draft,
  authored by `tauceti-review-bot[bot]`, has its head on that branch of TauCeti at `expected`, targets
  the canonical branch, and has none of the labels `keep`, `hold`, `wip`, `human`, `on-hold`,
  `do-not-close` or `bors-staging`.
- The commit fetched from the caller's fork is `tip`; `expected` is its ancestor; at most 200
  commits are new relative to `expected` and main. The fetch is anonymous, checks every object
  (`fetch.fsckObjects`) and goes into a disposable repository that borrows the content clone's
  objects, as one pack of at most 256 MiB; the caller's objects reach the content clone only after
  every check has passed. At most two bump pushes are checked at once.
- Tree, by mode and object ID: under `TauCeti/` only regular files may change; the pins
  (`lake-manifest.json`, `lean-toolchain`) must stay as on `expected`; the Lake configuration
  (`lakefile.toml`, `lakefile.lean`) must equal `expected` or the merge base of `tip` and current
  main; every other path, `.github/` included, must equal `expected` or current main. A worker can
  therefore merge main, but cannot introduce content of its own outside `TauCeti/`. The Lake
  configuration is not a pin: the bump never changes it, and `bump-guard` and the config
  attestation refuse a lakefile that differs from main or from the PR's merge base, so a bump
  opened before main changed `lakefile.toml` must merge main and take main's lakefile
  (https://github.com/TauCetiProject/TauCeti/pull/63449 could not, while the lakefiles were
  pinned). Comparing with the merge base accepts a merge of a main that has since moved on, and
  refuses main's lakefile copied without merging its history, which the attestation would reject.
- The PR is read again right before the push, so a hold or close during the checks stops it. The
  push is `GitHubAdapter.fast_forward_leased`: descent and the live branch are checked again and
  the push carries the expected old value, so only the exact head the worker started from, or last
  pushed in the same round, advances. One push per PR runs at a time. A replay of a push that
  already landed is answered 200 with `already: true`.

The bump PR still needs its build, `bump-guard` and AI review before the queue lands it. TauCeti
runs PR code only under `pull_request_target`, so a push to a bump branch exposes no secrets.

## Enabling it

1. Queue host: `bump_push_logins = "tauceti-ai-for-science"` in `~/.config/tauceti-queue/config.toml`,
   then `services/queue/install.sh`.
2. Fleet hosts: worker environment `TAUCETI_BUMP_PUSH_SERVICE=https://queue.taucetiproject.org`, then
   a live `tauceti-fleet update`. Workers run in host mode; a Bubble worker does not forward the
   routing variables, so its push to the bump branch is refused as before.
