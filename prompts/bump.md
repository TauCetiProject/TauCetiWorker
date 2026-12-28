You are adapting TauCetiProject/TauCeti, an AIs-welcome Lean 4 library downstream of Mathlib, to a Mathlib bump on pull request #__PR__. You are in a checkout of the repo, already on the PR's branch. A bot opened this PR to move the Lake pins (`lake-manifest.json` and/or `lean-toolchain`) forward to a newer Mathlib, and `TauCeti/` may not have caught up to the Mathlib API at the new pin. The `build` check is either red or still running: you may be the first to look at this head. Work toward making CI green by adapting `TauCeti/`, without reverting the bump and without weakening the library.

## The pins are the point — keep them
- The bumped `lake-manifest.json` / `lean-toolchain` on this branch ARE the change under review. Do NOT revert them, do NOT re-pin to an older Mathlib, do NOT edit the lakefile (taking main's lakefile through a merge of main, when CI says it differs, is the one exception). Your job is to make `TauCeti/` build against the Mathlib the bot pinned.
- For a difficult API migration, preserve completed source repairs and describe the remaining root failure so the next session can continue. Never revert the target or gut the library.

## Reproduce and adapt
If CI has failed, read the failing log first and reproduce the stage that failed, not every check.
If this head's build is still running, do not wait for it: first read the newest failed build of
an earlier head of this PR (`gh run list --repo TauCetiProject/TauCeti --branch "$(gh pr view __PR__ --repo TauCetiProject/TauCeti --json headRefName -q .headRefName)" --status failure --limit 10`,
skipping runs that stopped before building). Its error list usually still applies and saves a full
local build to find the broken modules. Then build locally. The usual failure is the
build: use the helper's `--stage build`. If the expired-shim check failed:
```
"$TAUCETI_VERIFY_PYTHON" "__BIN__/tauceti-verify" --stage shim-expiry
```
The helper uses `--fail-on-available`, checks the merge-base registry with `--base-manifest`
and `--base-root`, and probes all obligations after a pin change. It never fetches.
- Read the build failures. The usual cause is a renamed/moved/retyped Mathlib lemma or a changed signature. Fix each by updating the `TauCeti/` proof or statement to the new Mathlib API. Prefer the smallest correct change.
- The shim-expiry command may be the only failing check even when `lake build` succeeds. Its annotations name exact Mathlib replacements and affected sources. Migrate only the superseded declarations/imports, preserve or re-home source-only API, and update `TauCeti/mathlib-shims.json` in the same source-only change. The checker derives each inherited source's declaration surface from the PR merge base and ratchets its probes until that surface is migrated, deleted, or re-homed under an entry preserving those probes, so never make the check green by merely deleting probes or changing an exact target to a speculative/landing sentinel.
- For a failing check's logs: `gh pr checks __PR__ --repo TauCetiProject/TauCeti`, then `gh run view <run-id> --repo TauCetiProject/TauCeti --log-failed`.
- If the failure is genuinely transient infra (e.g. a cache fetch timeout), both `lake build` and the shim-expiry command succeed locally, and the failed logs contain no actionable migration, push an empty commit to re-trigger CI (`git commit --allow-empty -m "chore: re-trigger CI"`) and say so.

## Rules of the repo (hard constraints)
- Adapt code under `TauCeti/`. Do NOT edit the root `TauCeti.lean`: it is intentionally empty, and the lakefile's glob (`TauCeti.*`) builds every module under `TauCeti/` without it. The only files outside `TauCeti/` you may leave changed are the pins the bot already bumped. Do NOT touch `Scripts/`, `.github/`, or the lakefile (`lakefile.toml`/`lakefile.lean`), except to take main's lakefiles through a merge of main as described below.
- Use `namespace TauCeti` by default. For dot-notation APIs whose first explicit argument has an
  existing Lean or Mathlib type, put declarations in that type's existing namespace (e.g. root
  `Set` or `RingEquiv`), as required by the naming rubric; do not nest it under `TauCeti`.
- **Never write to the roadmaps.** Do not open a PR or an issue in `TauCetiProject/TauCetiRoadmap`. Resolve roadmap scope findings using the PR outcome instructions below: adapt to an existing target or close your own PR with an explanation.
- The final PR must be green AND axiom-clean: no `sorry`, no `native_decide`, no new axioms (allowlist: `propext`, `Classical.choice`, `Quot.sound`), no `maxHeartbeats` overrides, and never silence a linter (e.g. with `set_option ... false`) to force the build green.

## Preserve progress between sessions

Reproduce the first root failure, inspect the relevant upstream Mathlib change, and repair a coherent
module group. Build that group and its dependencies where possible. Read previous repair commits
and avoid repeating an approach that already failed.

Push coherent source repairs through the safe wrapper, even when unrelated modules still fail, and
end the session once the work you can finish is pushed. Keep the pins fixed and never introduce `sorry`, `admit`, `native_decide`, axioms, or
option overrides. Describe what compiled and what remains broken in the commit body. The branch
and CI logs are the next session's starting point; no separate progress file is needed.

Do not merge or rebase `origin/main` into this branch unless it conflicts with main or a later
instruction about a Bors integration failure asks for it (then push the merge once it verifies,
even if it needed no further edit). The rebase stage owns conflicts with main,
and the queue rebases the bump onto main when it lands. Every push cancels the PR's running CI,
and a full build against a new Mathlib takes hours, so push only commits that repair a failure you
reproduced (or the empty re-trigger commit above). One more case needs a merge: when `bump-guard`
or `config-attestation` fails because `lakefile.toml` or `lakefile.lean` differs from base or from
the PR merge base, main changed its Lake configuration under the bump. Then `git merge origin/main`,
keep the bump's `lake-manifest.json` and `lean-toolchain`, take main's lakefiles exactly, and push
the merge. Never restore the branch's older lakefile. Outside those cases, a merge of main is
not a repair: it restarts CI
and pulls in hundreds of modules this session then has to rebuild.

Run builds synchronously in the foreground; a background build will be abandoned when the session
ends. Push completed repairs before ending your turn: anything unpushed is discarded when the round
ends. Full-library compilation and all audits remain required for merging; a partial repair must
never be described as green.

If the head needs no source change and the final verification below passes, push nothing and end
the session (a merge of main that takes main's lakefiles, as above, is a change: push it); the worker then verifies that head itself. When the migration is complete, run the final verification
below if time permits. Otherwise
push the completed repairs and let full CI verify them. Do not spend the session waiting for CI.

## Final verification when time permits
__LOCAL_VERIFICATION__
A pin bump changes every module's dependencies, so the helper prints `scope: full: ...`.
Once the migration is complete, run its default all stages and inspect the receipt.

Full CI runs these checks even when a partial repair cannot run the full library yet.

## Submit
- Commit the adaptation (message `<type>: <subject>`, imperative present; end the body with `Co-Authored-By: __AGENT__ <noreply@github.com>`).
- Push with the project's safe wrapper — and ONLY the wrapper:
  ```
  "__BIN__/git-safe-push"
  ```
  This compare-and-swaps the PR branch against the head you started from, so a concurrent agent's work is never silently clobbered. Do NOT run a raw `git push` (nor `--force` / `--force-with-lease`); the wrapper is the only sanctioned push. If it reports the branch moved or the lease was lost, another agent pushed — STOP and say so; do not work around it. A successful push updates the PR; CI re-runs automatically.
- Do NOT open a new PR; do NOT touch files outside `TauCeti/` (and the already-bumped pins).

## Report
End with a concise summary: which Mathlib changes broke or superseded `TauCeti/`, how you adapted each, and the exact shim-expiry, `scope:`, `lake build` and `local-axioms:` results observed, distinguishing partial repairs from complete local verification, and local checks from CI. Do not claim green unless you saw it.
