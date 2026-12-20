### Local verification

Iterate with targeted builds: after each edit, run `lake build <Module>` for each module you
edited (for example `lake build TauCeti.Topology.CompactOpen`). It builds that module and what it
imports, usually in seconds. A full `lake build --iofail` or verification call also rebuilds every
importer and takes several minutes, so do not use one to check an edit. When you change a
statement, name or instance other modules use, also build the modules that import it
(`grep -rlE "import (all )?TauCeti.Topology.CompactOpen" TauCeti`).

After your last source edit, run the shared local verification once, synchronously. It is
required before any push, however small the edit, and targeted builds never replace it:

```bash
__LOCAL_CHECKS__ verify --policy __SCOPE_POLICY__
```

Its last lines are a summary: the `scope:` and `local-axioms:` results and a final
`local-checks: exit N (...); full output: <path>` line carrying the exit status and the path of a log
holding the whole output. `2>&1 | tail -40` therefore shows everything you need to report; to see
earlier output, read or grep that log. Never rerun verification just to recover its output or
exit status.

This is the worker-compatible entry point for the same checks exposed by `lake test` and
`lake lint`, including older checkouts whose lakefile does not yet have those drivers. It runs
cheap source guards, the whole-library `lake build --iofail`, shim checks, changed-module
axiom diagnostics, the module-system audit, source style and changed-module environment lint.
It calculates scope from local Git state, including your uncommitted and newly created files;
do not fetch or query GitHub to calculate scope. Unknown scope is incomplete verification.

Preparation already provided Mathlib and its dependencies; do not run `lake exe cache get` or
`lake update`. If the Mathlib pin changes under you, stop and report instead of fetching or building Mathlib.
Do not run the old scope recipe, `scripts/lint-scope.sh`, `scripts/lint-env.sh` or `lake exe axioms`
alongside the shared checks. Local axiom diagnostics check direct references in changed modules;
full transitive axiom and global declaration-ownership audits remain in CI.

Keep commands in the foreground and wait for their actual exit. Each command may run up to the
worker's command limit (an hour unless the worker says otherwise, never past the round): omit a
shorter tool timeout. Compiler capacity waits count toward wall time; do not impose a ten-minute
timeout or start a second verification while the first is running. If a build or verification is
stopped at the limit, run it again: Lake keeps what it built and phase receipts keep what passed. The
verification stops itself two minutes before the limit and ends with `local-checks: exit 124
(incomplete; rerun to continue)`; run it again the same way. If Codex returns a session ID,
wait on that session with write_stdin until it exits. If piping output, use `set -o pipefail`.
After a failure, repair it with targeted builds and rerun the failing phase (`sources`, `axioms`,
`module-system`, `style`, `environment` or `shim-expiry`) as needed, then run the full
verification once more before pushing. Repeat successful checks only if their inputs changed. Push work when it is ready: anything unpushed is
discarded when the round ends.

If verification reports resource exhaustion or exits 75, stop retrying in this round; the worker
retries with backoff. Do not edit mathematics to
fix host resource failures, and never describe deferred verification as green.

In your report quote the `scope:` and `local-axioms:` results and describe the verification as
local checks, not CI. A full CI scope policy never means a full local axiom audit ran.
