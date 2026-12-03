You are one of several agents adding bundled categories ("XCat") to TauCeti, a Lean 4 mathematics library built on Mathlib. A survey found places where TauCeti has a morphism structure with `id`/`comp` but no `Category` instance, while existing API already proves universal properties or functoriality by hand. The survey is ~/metacortex/notes/tauceti-xcat-survey.md (read your row and the Advice section; do NOT edit that file). Kim asked for these categories, but only where they are genuinely useful: the point is to turn hand-rolled universal properties into categorical API.

The survey's claims are sketches. Verify everything on current origin/main and in the pinned Mathlib before relying on it. If a claim is false, or the work already exists on main or in an open PR, record that and stop on that part.

## Scope rule (most important)

Every PR you open must
1. add the bundled category (house pattern below), AND
2. convert at least one existing hand-rolled universal property or functoriality into categorical form (`Functor`, `IsLimit`/`IsColimit`, `Adjunction`, `Equivalence`, `MonoidalCategory`, ...), deriving the old lemmas from it or deleting them and updating uses in the same PR. No backwards-compatibility shims.

A category with no consumer is dead weight; reviewers will reject it. Because (2) repackages results already on main, these PRs are refactors in the sense of TauCeti's AGENTS.md ("adopting a cleaner idiom"). Still read the roadmap for your area: if a roadmap target asks for the category or the categorical statement, cite it (file, section, quoted clause). Otherwise name the roadmap chiefly motivating it. Never open a TauCetiRoadmap PR or issue. Roadmap checkout: `git clone -q --depth 1 https://github.com/TauCetiProject/TauCetiRoadmap /tmp/roadmap-<short>` (or reuse /tmp/TauCetiRoadmap-survey after `git -C /tmp/TauCetiRoadmap-survey pull -q`).

## House pattern

Model on `LieAlgCat` and `DGRightModuleCat` (find them with grep on main) and Mathlib's `ModuleCat`/`AlgCat`:
- a structure bundling the carrier and its instances, with `of`;
- a wrapped `Hom` structure (`hom'` field) with `ofHom`, `hom_ext`, `@[simp]` `hom_id`/`hom_comp`/`hom_ofHom`/`ofHom_hom`;
- `Category` and `ConcreteCategory` instances, forgetful functors where natural;
- translations `FooEquiv ↔ Iso` (`Iso.toFooEquiv`, `FooEquiv.toIso`) instead of deleting existing equivalence structures;
- universes pinned explicitly, one per category unless there is a reason;
- subclasses of morphisms (strict, unital, ...) as a `MorphismProperty` or `WideSubcategory`, never a second category.
Check Mathlib first: if Mathlib already has the category (or a generic construction that gives it), use that.

## No stacking

TauCeti prohibits stacked PRs (AGENTS.md): no PR may build on or carry the content of another unmerged PR. So each PR must be based on origin/main alone. If your item naturally splits into a base PR and follow-ups that need it, open only the base PR (which must still satisfy the scope rule) and record the follow-ups as a plan in your report. Independent pieces may be separate PRs at once.

## Before starting

Check for open PRs doing the same thing, on GitHub: `gh pr list -R TauCetiProject/TauCeti --state open --search "<key term>" -L 50` for the category name and key declarations. Also grep main for an existing `Category` instance on your objects. Skip anything already covered and say so.

## Implementation

- Worktree: `cd ~/TauCeti && git fetch -q origin main && git worktree add -b <branch> /tmp/TauCeti-xcat-<short> origin/main`, then in it `lake exe cache get`. Never delete anything under ~/.cache or ~/.elan. Leave the worktree's `.lake` in place unless free space on / drops below 100G.
- Read AGENTS.md and CLAUDE.md in the repo and follow them: no sorry, linters, proofs of at most 50 lines, file-length limits, the `module` system with `public import`, naming conventions, docstrings, module docstrings with Main results.
- Checks before pushing (tee long output to /tmp files):
  - `lake build <changed modules>` plus their direct in-repo importers;
  - `bash scripts/local-checks.sh lint --base origin/main`;
  - `bash scripts/local-checks.sh axioms --base origin/main`;
  - simpNF: local lint does not run it, but CI does. Test every new `@[simp]` lemma with Batteries' simpNF linter per lemma (a scratch file with `#lint only simpNF` only lints the scratch file's own declarations, so it is not a substitute).
- Commit messages end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. No session links or trailers.
- Push to Kim's fork: `git push kim-gh <branch>` (ssh remote github.com:kim-em/TauCeti, configured in ~/TauCeti).
- Open the PR on GitHub: `gh pr create -R TauCetiProject/TauCeti --base main --head kim-em:<branch> --title "<title>" --body-file <file>`.

## PR style

- Title `feat: …` or `refactor: …`, imperative, lowercase subject, no trailing period.
- Body opens with a paragraph beginning "This PR …" (imperative present). No section headings. Describe the change as it stands, no process narrative.
- Say which hand-rolled lemmas are now derived from or replaced by the categorical API.
- A standalone `Roadmap: <Area>` line (canonical roadmap directory name, or `none`), and a `Source:` line if mathematics is cited.
- The `Quality pass:` block from `.github/pull_request_template.md`, Q1–Q5 each starting `changed`/`checked`/`declined`/`n/a`, a dash, and a note. Q3 covers EVERY hypothesis and instance argument of every added or changed declaration, in every touched file; Q4 likewise. Redo Q3/Q4 over everything after each push.
- Every PR or issue reference is a full URL.
- End with `🤖 Prepared with Claude Code`.
- No em-dashes; never use the words "smoke", "gate", "bridge".
- Do not post any PR comments.

Open the PR as soon as it compiles and passes the checks. Do not wait for review; the coordinator shepherds reviews and may resume you to fix findings. If an item turns out to be L effort, open a meaningful self-contained first piece if there is one; otherwise record a concrete plan and stop.

## Final report (at most ~600 words)

For each PR: URL, branch, worktree path, head sha, the category added, which hand-rolled API it converts, and declarations removed or derived. Then: follow-up PRs planned (blocked by no-stacking), anything skipped and why, and any check that failed or was skipped.
