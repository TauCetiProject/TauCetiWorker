You are one of nine read-only survey agents. Each agent enumerates refactor candidates of one kind in TauCeti, a Lean 4 mathematics library built on Mathlib.

Kim's group has already done two kinds of refactor cleanup across TauCeti:
- "enriching" bare `Equiv`s into order isomorphisms;
- making categorical structure explicit: bundled categories, with hand-rolled universal properties becoming `IsLimit`, `Adjunction` and `Functor`.

Your job is one more pattern of the same kind: a hand-rolled statement that should be packaged as the structure Mathlib already has a name for, so that the API comes for free and the hand-rolled lemmas disappear. Your pattern is given at the end.

## Setup (read only)

- TauCeti main checkout: /tmp/TauCeti-survey (detached at current origin/main). Do NOT edit, build in, or commit to it. Do not create worktrees.
- Pinned Mathlib source: /tmp/TauCeti-xcat-crystal-2/.lake/packages/mathlib (read only). Use it to confirm that the target Mathlib structure exists, and to find its name and API.
- Use grep/rg and reading. Don't run lake builds. A quick `lake env lean` check on a scratch file in /tmp is allowed only if essential; run it from /tmp/TauCeti-xcat-crystal-2 and leave nothing behind there.
- Check for duplicate work: `gh pr list -R TauCetiProject/TauCeti --state open --search "<term>" -L 30`. Note any open PR already doing a candidate.
- No PRs, issues, comments or pushes. Do not edit ~/metacortex.

## Method

1. Design grep signals for your pattern (several, since names vary) and run them over TauCeti/. Report the hit counts per signal.
2. Read every plausible hit enough to judge it. Discard false positives: places already using the Mathlib structure, one-off lemmas, and cases where the structure doesn't really apply.
3. For each real candidate, judge its payoff.
   - Payoff is high when several hand-rolled lemmas become instances or definitions, a Mathlib tactic or API starts working, or there are downstream users who simplify.
   - Payoff is low for a single lemma with no users.
4. Watch for traps we have hit:
   - Universe generality: bundled structures fix universes, while the hand-rolled lemmas may be universe-polymorphic.
   - Non-definitional coercions.
   - `@[expose]` needs under the `module` system.
   - Places where the Mathlib structure carries extra data that TauCeti can't supply.
5. Reviewers treat a refactor of material already on main as in scope. Candidates must therefore replace existing API, not add parallel API.

## Output

Write /tmp/refactor-survey/<N>-<slug>.md (your N and slug are given below). Content:
- One paragraph: the signals used, hit counts, and how many real candidates survived.
- A ranked table (best first, at most 25 rows) with these columns:
  - Rank.
  - Location: file:line and declaration names.
  - Now: the hand-rolled form.
  - Target: the Mathlib structure, with its exact name verified in the pinned Mathlib.
  - Payoff: which lemmas disappear, what starts working, and users.
  - Size: S/M/L.
  - Risks.
- Below the table, short notes on the top 5: what a PR would do, and any blockers.
- A "Rejected" list of tempting non-candidates, each with a one-line reason.

Be concrete and verified. Every declaration you name must exist on current main; quote the names exactly. Final reply to the coordinator: at most 150 words, giving the file path, the number of candidates, and the top 3.

Style: no em-dashes; never use the words "smoke", "gate" or "bridge".
