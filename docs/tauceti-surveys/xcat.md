# TauCeti: hand-rolled categories without a bundled XCat (survey, 2026-12-01)

Surveyed TauCeti main at 1170c0e0. Method: grep for morphism structures with `id`/`comp` that no
`Category` instance refers to (27 hits), plus a sweep for hom types the name-based grep misses.
Each candidate was then read for the usefulness test: does existing API already construct objects
with universal properties, or hand-roll functoriality, that a bundled category would turn into
`IsLimit` / `Adjunction` / `Functor` / `Equivalence` / monoidal statements? Cited declarations were
spot-checked; Mathlib "has nothing to reuse" claims came from an unpinned Mathlib checkout and memory,
so recheck them before starting.

## Tier 1: clear payoff

| Rank | Category | What it would turn into categorical API | Size |
|---|---|---|---|
| 1 | `DGAlgCat` + `AInfinityAlgCat` (DGAlgHom, AInfinityHom) | Bar–cobar adjunction already proved by hand (`cobarBarHomEquiv`, `toCobarBar`, `cobarBarCounit`, triangle and naturality lemmas in `AInfinity/Algebra/Cobar/Adjunction.lean`); Sullivan lifting `exists_dgAlgHom_comp_eq` as a lifting property; cohomology, de Rham, cubical chains as functors; DG restriction of scalars (`restrictScalarsComp`) as a pseudofunctor; A∞ hand-rolled `IsIso`. About 55 files. | M each, build together |
| 2 | `FanCat` (FanHom) | Binary product with `prod_unique`; fans to schemes and to analytic spaces as product-preserving functors (`algebraicMap_comp`, `isIso_algebraicProdComparison`, `algebraicProdIso`); `FanEquiv` as `Iso`. 41 files. | M |
| 3 | `HuberPairCat` (Huber.Pair.Hom) | `IsCompletedPushout` is a hand-rolled pushout; completion (`completionHom`) as a reflector; `Spa` as a functor into the existing `PreAdicSpace` category. About 100 files. | M |
| 4 | Hilbert C*-modules with adjointable maps (AdjointableMap) | Roadmap CategoricalOperatorAlgebras CA1a names this C*-category explicitly. `adjoint_id`/`adjoint_comp` already form a dagger functor; TauCeti has `DaggerCategory`, `CStarCategory` and the `HilbertCat` template. | M (dagger linear), L (full C*-category) |
| 5 | `CoefficientSemifieldCat` (cluster algebras) | Products and indexed products with uniqueness (`prod_unique`, `pi_unique`); free object (`Qsf`, `evalEquiv`, `hom_ext`); equivalence with zero-sum-free semifields (`withZeroMapEquiv`). ClusterAlgebras roadmap §0.1 asks for these limits. | M |
| 6 | Crystals (StrictHom) | Tensor is a bifunctor with associator (`tensor_comp`, `tensorAssoc`); coproducts (`sigma_ext`). Monoidal category; roadmap asks for the unit. Coordinate with SchubertGeometry S4.1, which says to build one crystal category only. | S–M |
| 7 | Integral Hodge structures (HodgeStructure.Hom) | Hom already has everything `Preadditive` needs; dual, internal Hom and Tate twist are hand-rolled functors (`internalHomMap_comp`, `tateTwist_comp`). Rational mixed/polarizable categories exist; the integral pure one doesn't. ComplexTori roadmap. | M |
| 8 | Weil–Deligne parameters | `prodMap`, `dual`, `twist`, `tensor` all with hand-rolled `id`/`comp`: a rigid symmetric monoidal category with biproducts. | M |

## Tier 2: worthwhile, with a caveat

| Rank | Category | Payoff and caveat | Size |
|---|---|---|---|
| 9 | Serre graphs, graphs of groups | π₁ functoriality and base-change naturality by hand; `StallingsGraph` has a category but the `SerreGraph` it is built on doesn't. Caveat: mixed universes; could reuse `Quiv`. | S–M each |
| 10 | Faithfully flat descent data | Base change "fully faithful and essentially surjective" proved by hand hom bijections. Caveat: Mathlib's `DescentData` pseudofunctor may be the right home instead of a new XCat. | S–M |
| 11 | Diffeological spaces (DSmoothMap) | Docstring claims cartesian closedness; `curryEquiv`, `eval`, products exist; `CartesianClosed DiffCat` is the statement. Good Mathlib upstream candidate. Few consumers today. | M |
| 12 | Elliptic-curve isogenies | Zero morphisms, Frobenius twist as a functor, Verschiebung naturality square by hand. Caveat: `Over (Spec F)` is arguably the right home. | M |
| 13 | C*-algebras (`CStarAlgCat`) | Hand-rolled sequential colimit cocones (`IsSeqColimitCocone`), inductive limit `lift`/`lift_unique`, min/max tensor bifunctoriality, free unitary object, products, quotients. Caveat: L; split into nonunital/unital and colimits first. | L |
| 14 | Exponential groups | `IsCompletion` is a universal arrow: completion ⊣ forgetful. Few consumers. | S–M |
| 15 | Formal groups over a fixed ring | Points and curves functors, hand-rolled `FormalGroupIso`. The high-value deformation statements live on the ring side instead (see below). | M |
| 16 | Simplicial complexes (SimplicialMap) | Seven hand-rolled functors (realization, subdivision, order complex, skeleta, joins, chains), but no universal properties. Packaging only. | M |

## Not worth it

- GHom: already identified with `Under (GrpCat.of G)` (`GHom.equivUnderHom`).
- FiniteHolomorphicMap: `nonconstant` field rules out identities in general.
- SimilarityHom: composition changes the scale index; graded, not a category.
- Hodge `IsMorphism`: unbundled Prop predicate.
- Strict / strictly unital A∞ maps: use a `MorphismProperty` / `WideSubcategory` of `AInfinityAlgCat`.
- PositiveDegreeMap, GradedLieHom, JordanStarMap, RestrictedLieHom, CurvedDGConnectionHom: no consumers or universal properties.
- PreLambdaHom: revisit when special λ-rings and the Witt-vector cofree adjunction exist.
- G-topology ContinuousMap: revisit when rigid/G-ringed spaces need a category.
- Lower priority after the Tier 1/2 items: AInfinityBimoduleCat (S), CurvedDGAlgCat (S, after DGAlgCat), integral lattice / discriminant form groupoids, analytic Belyi pairs.

## XCat exists, universal property still by hand (cheap wins)

- `freeProfiniteGroup.lift`/`lift_unique` (and ProC, ProP, pointed): an `Adjunction` with the forgetful functor.
- `WeilRestriction.homEquiv` with `homEquiv_comp`: Weil restriction ⊣ base change on `CommAlgCat`.
- Big Witt vectors `lift`/`lift_unique` (`WittVector/Big/Limit.lean`): `IsLimit` in `CommRingCat`.
- Formal-group deformations: `map_id`/`map_comp` along `π.comp f = ρ` instead of a functor on the existing `ArtinLocalAlg`; Lubin–Tate universality as `RepresentableBy`.
- Milnor K-theory, cubical singular chains: `map_id`/`map_comp` instead of functors from `CommRingCat` / `TopCat`.
- `PreTilt.wittVectorHomEquiv`: looks like an adjunction on perfect rings.

## Advice

1. Every XCat PR should convert at least one existing hand-rolled universal property into categorical form (an `IsLimit`, `Adjunction`, `Functor` or `Equivalence` that replaces or wraps the old lemmas). A category with no such consumer is dead weight.
2. Follow the house pattern (`LieAlgCat`, `DGRightModuleCat`): bundled carrier, wrapped `Hom`, `ConcreteCategory`, `of`/`ofHom`, `hom_ext`, and `FooEquiv ↔ Iso` translations rather than deleting existing equivalence structures.
3. Pin universes explicitly (one universe per category, as the DG module category does).
4. Subclasses of morphisms (strict, unital, …) become a `MorphismProperty` or `WideSubcategory`, not a new category.
5. Check Mathlib first for each item (C*-algebra, diffeology, descent-data and over-scheme homes in particular).
6. Several items touch roadmap structure (CA1a, crystals S4.1, ClusterAlgebras §0.1, ComplexTori). Turning the rest into roadmap targets is a TauCetiRoadmap decision, not agent work.

## Implementation (started 2026-12-02)

PRs on GitHub TauCetiProject/TauCeti from kim-em branches; agent brief: xcat-brief.md.

| Item | PR | Status / follow-ups |
|---|---|---|
| 5 CoefficientSemifieldCat | https://github.com/TauCetiProject/TauCeti/pull/50992 (6e053326) | merged 2026-12-02; follow-up https://github.com/TauCetiProject/TauCeti/pull/52564 (free ⊣ forget); equivalence with a new `ZeroSumFreeSemifieldCat` |
| 6 NormalCrystalCat, monoidal, coproducts | https://github.com/TauCetiProject/TauCeti/pull/50998 (2a9d9d41) | merged 2026-12-02; follow-up https://github.com/TauCetiProject/TauCeti/pull/52563 (crystal as coproduct of components) |
| 4 HilbertModuleCat, full CStarCategory (CA1a) | https://github.com/TauCetiProject/TauCeti/pull/50999 (7a21dc02) | merged 2026-12-02; follow-ups: orthogonal sums after #42701, compact operators as ideal, HilbertCat ℂ ⥤ HilbertModuleCat ℂ |
| 2 FanCat, binary products | https://github.com/TauCetiProject/TauCeti/pull/51000 (3838a09f) | blocked on scope (additive once prod_unique kept); Kim chose: add FanCat ⥤ Scheme in this PR (in progress); follow-ups: FanCat.{0} ⥤ Scheme preserving products, analytic functor, prodMap via prod.map |
| 7 HodgeStructureCat n (integral), Tate twist functor | https://github.com/TauCetiProject/TauCeti/pull/51001 (783e7a9a) | closed 2026-12-02 (scope: additive, no consumer); redo once a complex tori functor or roadmap target exists; unwrapped Hom like the rational Hodge categories; follow-ups: free f.g. full subcategory with dual/internal Hom functors, complex tori functor once a category exists |
| 1a DGAlgCat, cobar corepresentable | https://github.com/TauCetiProject/TauCeti/pull/50993 (cf0891ad) | merged 2026-12-02 |
| 1b AInfinityAlgCat, linearPart functor reflecting isos | https://github.com/TauCetiProject/TauCeti/pull/51002 (d382657d) | merged 2026-12-02; follow-up https://github.com/TauCetiProject/TauCeti/pull/52575 (cobarBar ⊣ toAInfinity); later: cohomology functor; quasi-isos as MorphismProperty; restriction of scalars pseudofunctor |
| 3 HuberPairCat, spaFunctor (fully faithful on complete Hausdorff) | https://github.com/TauCetiProject/TauCeti/pull/51003 (bd13fbdb) | merged 2026-12-02; follow-up https://github.com/TauCetiProject/TauCeti/pull/52568 (completion reflector + IsCompletedPushout as colimit); spaFunctor.mapIso in Pullback/Coherence |
| 8 WeilDeligneCat, biproducts, twist equivalence | https://github.com/TauCetiProject/TauCeti/pull/51009 (0c6b0f48) | awaiting CI and re-review; follow-ups: dual functor, symmetric monoidal tensor, prodMap as biprod.map, Linear + rigid on f.d., baseChange/restrict functors, res ⊣ ind |
| Diffeology: DiffCat, cartesian closed, manifolds fully faithful | https://github.com/TauCetiProject/TauCeti/pull/51383 (8f95ba40) | verdict: one S PR (DiffCat, MonoidalClosed, manifolds fully faithful); packaging, no consumer; Kim chose: open PR anyway (in progress) |
| Simplicial complexes: OrderedSimplicialComplexCat, chains/realization functors, homology comparison natural iso | https://github.com/TauCetiProject/TauCeti/pull/51380 (e88759d0) | verdict: `OrdSCCat` with realization, chains, homology comparison as natural iso (S); later the ordered simplicial set of FinitenessAndDualityOfGroups §5.5 (L); Kim chose: open OrdSCCat PR (in progress) |
