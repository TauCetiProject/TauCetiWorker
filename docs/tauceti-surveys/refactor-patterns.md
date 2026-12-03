# TauCeti: refactor survey, nine "use the structure Mathlib already names" patterns (2026-12-03)

This survey follows the order-isomorphism enrichment and the XCat categories (xcat.md).
- Nine read-only agents surveyed TauCeti main at f7a2345c5 against the pinned Mathlib.
- Each one designed its own grep signals, read the hits, and verified the declaration names.
- Full ranked tables, rejected lists and per-candidate notes are in docs/tauceti-surveys/refactor-patterns/<N>-<slug>.md (agent brief: refactor-patterns/brief.md).

Every candidate replaces API that is already on main; none adds a parallel API. That is what keeps them inside the AI scope rubric.

## Yield by pattern

| # | Pattern | Real candidates | Verdict |
|---|---|---|---|
| 1 | Galois connections / closure operators | 11 | Good: several S `ClosureOperator.ofPred` refactors; adjunction iffs are mostly packaged already |
| 2 | Bundle subobjects | 11 | Good: 3 clear PRs |
| 3 | Bundle morphisms | 24 (about 230 lemmas) | Best: 54 bare "twin" defs next to an existing bundled map carry 175 restated lemmas |
| 4 | Missing algebraic instances | 14 | Modest: TauCeti mostly gets this right; leftover is `g ↦ automorphism` actions without `→*` |
| 5 | Universal properties as `Equiv`s | 18 | Good: top 9 have a Mathlib/TauCeti model to copy |
| 6 | Quotients | 11 | Low: `RingQuot`/`RingCon`/`Setoid.ker` already used widely |
| 7 | Filter / analysis idioms | 16 | One big item, the rest small |
| 8 | Gradings / direct sums | 9 | Low: `InternalGrading` has 3541 uses already |
| 9 | Functoriality in existing categories | 18 | Good: a few high-use adjunctions |

## Cross-pattern shortlist (best payoff per effort first)

| Rank | Candidate | Pattern | Payoff | Size | Notes |
|---|---|---|---|---|---|
| 1 | Sobolev twins: `W1p.value`/`gradient`, `Sobolev1JetLp.value`/`gradient`, then `Wkp.value`/`firstOrder`/`iteratedGradient` and `EvolutionSpace`/`GraphStep` | 3 | about 47 lemmas go; 7316 uses compile unchanged (qualified calls) | S–M | Make the bare def the `ContinuousLinearMap` and drop the `*L` twin. The same mechanical move applies to the other twins: `riemannForm`/`factor` (18 lemmas), `spatialTrace` (10) |
| 2 | Free profinite / pro-C / pro-p / pointed groups `lift`/`map`/`map_id`/`map_comp` | 9 | `freeProfiniteGroup.lift` has 58 uses, `freeProP.lift` 41 | M | Profinite case is `GrpCat.adj` composed with `ProfiniteGrp.ProfiniteCompletion.adjunction` |
| 3 | Closure-operator batch: `Subgroup.congruenceClosure`, `deltaStabilization`, descent `saturation`, `Filtration.ambientNullAugmentation`, `Submodule.saturation` | 1 | 4 to 8 lemmas each | S each | `ClosureOperator.ofPred` / `mk₂`; independent files, so separate PRs |
| 4 | `pTypicalCurveSubgroup` as `⨅ (frobeniusCurve q).ker` | 2 | existing `_eq_iInf_ker` becomes `rfl`; 7 closure lemmas go | S | |
| 5 | Hopf translations `rightTranslationAlgEquiv` and twins as `G →* (H ≃ₐ[k] H)`, `MulAction.stabilizer` | 4 | about 14 lemmas | S–M | def, not global instance |
| 6 | Continuous Kähler differentials (Laurent, étale extension, Puiseux): `lift`/`lift_unique`/`existsUnique_compDer_eq` | 5 | 3 files collapse to `LinearEquiv` onto continuous derivations | M | model: TauCeti `continuousLinearMapEquivDerivation` |
| 7 | `NumberFieldOrder.Hom`: `CoeFun` to `FunLike` + `RingHomClass` | 3 | 8 `Hom.map_*` lemmas go; `map_sum`/`map_pow` start working | S | |
| 8 | `TopologicalAbelianization.lift` and `ArtinGroup.lift` as `Equiv`s | 5 | 15 refs in 5 files / 2 callers | S each | models: `Abelianization.lift`, `CoxeterSystem.lift` |
| 9 | Weyl-invariant subring and `dotAlternatingSubmodule` via `FixedPoints.subring` / Mathlib action | 2 | `weylReindex` + 14 closure lemmas | M | Mathlib provides the action as a def, not a global instance; TauCeti declares it as an instance (scoped if a diamond is possible) in the same PR |
| 10 | Weil restriction `homEquiv` to `Adjunction` with `CommAlgCat` base change | 9 | finishes the half-done cheap win | M | universes need pinning |
| 11 | Subdifferential expansion hypothesis (Alexandrov, Monge–Ampère, optimal transport) as `IsLittleO` | 7 | 72 occurrences in 6 files | L | needs one local filter abbrev |
| 12 | Tate modules `lift`/`lift_unique`/`map` as `IsLimit` + functor | 9 | 9 files | M | check overlap with open PR https://github.com/TauCetiProject/TauCeti/pull/48311 |
| 13 | `ZerothHomotopy` as a `Con` on `pathSetoid` | 6 | 6 instance proofs go | S | |
| 14 | `LSeriesConverges` as conditional `Summable` | 7 | 41 uses, one file | S–M | |
| 15 | `Subring.IsIntegralMeasure` | 2 | 9 closure lemmas | S | no users yet: cheapest now |
| 16 | `polynomialHull` / `mholomorphicHull` as `extentClosure` | 1 | hull lemmas go | M | conflicts with https://github.com/TauCetiProject/TauCeti/pull/42771; wait |
| 17 | Peirce decomposition; Morse-index grading | 8 | 18 / 5 projection lemmas | M | |

## Traps found

- `dominantChamber` (44 user files) looks like a `PointedCone`, but lives under `[Preorder R]`.
- `PositiveDegreeMap` and `PolynomialLaw.Determinant` have `CoeFun` but a non-injective coercion, so no `FunLike`.
- Lie automorphisms `L ≃ₗ⁅R⁆ L` have `One` but no `Group` instance in the pinned Mathlib. TauCeti adds it (as `LinearEquiv.automorphismGroup` does for `≃ₗ`), in the same PR as the `tangentAd`/`Ad` and diagram-automorphism refactors (`refactor-patterns/4-algebraic-instances.md` rows 6 and 10), which then collapse about 14 law lemmas into `map_*`.
- `IsLyapunovStable`: wait for https://github.com/TauCetiProject/TauCeti/pull/52557.
- `Chow.NumericallyEquivalent` as `Setoid.ker`: overlaps https://github.com/TauCetiProject/TauCeti/pull/52450.
- Quantitative conjecture statements (abc, Szpiro, Littlewood) are intentionally ε-explicit.
- Most `map_id`/`map_comp` rewrappings of ring maps would add a functor beside the lemmas without removing them, so they would be blocked on scope.
- Tooling: on main f7a2345c5, `scripts/local-checks.sh lint` crashed for one agent with a Batteries import conflict (`environment already contains 'Lean.Meta.DiscrTree.elements'`). Another saw `Batteries.Tactic.Lint` marked deprecated.
