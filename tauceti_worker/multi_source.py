"""Discover both inputs, then execute one unit on its originating forge."""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import json
import random

from tauceti_tools.forge import ForgeError

from .config import CodexAuthoringPaused, Die, NoProgress, log, roadmap_only
from .constants import AUTO_STAGES
from .review_state import ReviewState
from .survey import Counters, Survey, priority_note, survey
from .worker_sources import activate, deferring, native_source, source_config


def collect(w, opts, *, use_fleet_focus=True, display=False, progress=None):
    import os

    from .github_state import enabled as github_state_enabled
    from .github_transport import read_context
    from .source_claims import SourceClaims
    from .work_units import Worker, round_scope, want

    scope, global_pick, focused_round = round_scope(w, opts, use_fleet_focus, display=display)
    scope = "auto" if scope is None else scope
    umbrella = getattr(w, "umbrella", None)
    result = []
    if os.environ.get("TAUCETI_WORKER_FORGES") != "forgejo":
        if progress is not None:
            progress("surveying GitHub PRs")
        try:
            with read_context(retry=False):
                kwargs = {"progress": progress} if progress is not None else {}
                github = survey(
                    w.cfg,
                    w.gh,
                    w.rs,
                    w.counters,
                    deep=True,
                    stages=[stage for stage in AUTO_STAGES if want(opts.only, stage)],
                    selected_roadmap=scope,
                    numbers=opts.prs,
                    count_all_roadmaps=global_pick or focused_round,
                    cached_only=not opts.prs and scope in ("auto", "any") and github_state_enabled(),
                    umbrella=umbrella,
                    **kwargs,
                )
        except (Die, ForgeError, OSError, RuntimeError) as error:
            github = Survey(worker_id=w.cfg.wid, github_failed=True)
            github.errors.append(f"GitHub discovery unavailable ({type(error).__name__})")
        from tauceti_tools.forge import GITHUB, RepositoryRef

        reference = RepositoryRef(GITHUB, w.gh.repo)
        for stage in ("rebase", "review", "fix", "fix-ci", "bump", "lint-repair"):
            kind = github.kind(stage)
            for candidate in kind.actionable + kind.suppressed:
                candidate.source_repository = reference
        result.append(("github", w, github))
    if progress is not None:
        progress("surveying Forgejo PRs")
    try:
        source = native_source(w.cfg)
        cfg = source_config(w.cfg, source)
        worker = Worker(cfg, source, ReviewState(cfg, source), Counters(cfg), w.rc, SourceClaims(cfg, w.rc, source))
        native = survey(
            cfg,
            source,
            worker.rs,
            worker.counters,
            deep=True,
            stages=[stage for stage in AUTO_STAGES if want(opts.only, stage, source)],
            selected_roadmap=scope,
            numbers=opts.prs,
            count_all_roadmaps=global_pick or focused_round,
            umbrella=umbrella,
            progress=progress,
        )
        result.append(("forgejo", worker, native))
    except (Die, ForgeError, OSError, ValueError) as error:
        unavailable = Survey(worker_id=w.cfg.wid, github_failed=True)
        unavailable.errors.append(f"Forgejo discovery unavailable ({type(error).__name__})")
        result.append(("forgejo", None, unavailable))
    for name, worker, observation in result:
        if name == "github" and not observation.github_failed and github_state_enabled():
            enrich_targets(worker, observation)
        observation._round_scope = (global_pick, focused_round)
    return result


def _reviews_somewhere(w, opts):
    """Whether Review is enabled on a forge this worker works on, each asked about its own account."""
    import os

    from .work_units import want

    forges = os.environ.get("TAUCETI_WORKER_FORGES", "github")
    if forges != "forgejo" and want(opts.only, "review"):
        return True
    if forges == "github":
        return False
    try:
        return want(opts.only, "review", native_source(w.cfg))
    except (Die, ForgeError, OSError, ValueError):
        return False


def enrich_targets(worker, observation):
    """Compact survey rows omit bodies; reuse the existing cached inventory."""
    if not observation.open_prs:
        return
    from .github_state import read
    from .github_transport import read_context
    from .survey import origin_pr_url, work_target_keys

    try:
        with read_context(retry=False):
            available, rows = read(worker.gh.repo, "open_prs", _optional=True)
    except (Die, ForgeError, OSError):
        available, rows = False, None
    bodies = {
        (row["number"], row["headRefOid"]): row["body"]
        for row in rows or []
        if isinstance(row, dict)
        and isinstance(row.get("body"), str)
        and type(row.get("number")) is int
        and isinstance(row.get("headRefOid"), str)
    }
    lagging = [pr for pr in observation.open_prs if (pr.number, pr.head_oid) not in bodies]
    observation.target_inventory_available = available and not lagging
    # The survey and the cached inventory are two snapshots, so a push between them leaves a PR's
    # body listed only at its other head. Authoring may treat the targets that body names as the
    # PR's own when the survey's own focuses for the head it saw (read from the current body's
    # markers) name no area that body lacks; dedup and priority ordering keep requiring the exact
    # head. A PR the inventory does not list, or lists with other focuses, may hold any target.
    latest = {
        row["number"]: (row["headRefOid"], work_target_keys(row["body"]))
        for row in rows or []
        if isinstance(row, dict)
        and isinstance(row.get("body"), str)
        and type(row.get("number")) is int
        and isinstance(row.get("headRefOid"), str)
        and row["headRefOid"]
    }

    def accounted(pr):
        if pr.number not in latest:
            return False
        listed = {json.loads(key)[0] for key in latest[pr.number][1]}
        return set(pr.target_focuses) <= listed

    unlisted = [pr.number for pr in lagging if not accounted(pr)]
    observation.target_authoring_available = available and not unlisted
    # Every listed PR the survey did not see at that head holds its listed targets for authoring,
    # including one opened after the survey's snapshot.
    surveyed = {(pr.number, pr.head_oid) for pr in observation.open_prs}
    observation.lagging_targets = (
        [
            (number, head, targets)
            for number, (head, targets) in sorted(latest.items())
            if (number, head) not in surveyed
        ]
        if observation.target_authoring_available
        else []
    )
    if not available:
        observation.errors.append(
            "GitHub target-marker inventory unavailable; new authoring waits for complete target coverage"
        )
    elif unlisted:
        observation.errors.append(
            "GitHub target-marker inventory lacks the current markers of "
            + ", ".join(f"#{number}" for number in sorted(unlisted))
            + "; new authoring waits for complete target coverage"
        )
    elif lagging:
        observation.target_inventory_note = (
            "GitHub target-marker inventory lists "
            + ", ".join(f"#{pr.number}" for pr in sorted(lagging, key=lambda pr: pr.number))
            + " at another head; authoring treats the targets those bodies name as held"
        )
    observation.open_prs = [
        dataclasses.replace(
            pr,
            work_targets=work_target_keys(bodies[(pr.number, pr.head_oid)]),
            origin_pr=origin_pr_url(bodies[(pr.number, pr.head_oid)]),
        )
        if (pr.number, pr.head_oid) in bodies
        else pr
        for pr in observation.open_prs
    ]


def deduplicate(observations):
    """Prefer the existing GitHub proposal when the same head appears on both."""
    from tauceti_tools.forge import GITHUB, RepositoryRef

    known = []
    for name, worker, result in observations:
        if result.github_failed or worker is None:
            continue
        repository = worker.gh.repository if name == "forgejo" else RepositoryRef(GITHUB, worker.gh.repo)
        for pr in result.open_prs:
            known.append((name, pr, repository.pull_url(pr.number)))
    github = [pr for name, pr, _ in known if name == "github"]
    github_heads = {pr.head_oid for pr in github}
    github_targets = {target for pr in github for target in pr.work_targets}
    github_urls = {url for name, _, url in known if name == "github"}
    native_origins = {pr.origin_pr for pr in github if pr.origin_pr}
    # A fallback Forgejo listing may still hold an original that has since closed; only a current
    # listing is evidence that the GitHub copy is a duplicate.
    current_native = {
        url
        for name, worker, result in observations
        if name == "forgejo"
        and not result.github_failed
        and worker is not None
        and not getattr(result, "inventory_fallback", False)
        for url in (worker.gh.repository.pull_url(pr.number) for pr in result.open_prs)
    }
    for name, _, result in observations:
        duplicates = set()
        for pr in result.open_prs:
            if name == "forgejo" and (
                pr.head_oid in github_heads
                or bool(set(pr.work_targets) & github_targets)
                or pr.origin_pr in github_urls
            ):
                # An explicit GitHub copy names the original Forgejo PR. Keep
                # scheduling that original even when its head is also on GitHub.
                source = next(
                    (url for forge, candidate, url in known if forge == name and candidate.number == pr.number), ""
                )
                if source not in native_origins:
                    duplicates.add(pr.number)
            if name == "github" and pr.origin_pr in current_native:
                duplicates.add(pr.number)
        for stage in ("rebase", "review", "fix", "fix-ci", "bump", "lint-repair"):
            kind = result.kind(stage)
            kind.actionable = [candidate for candidate in kind.actionable if candidate.pr not in duplicates]


def _focus_slot(w, opts) -> bool:
    """Whether this round may be a fleet roadmap focus round (work_units.round_scope's conditions).
    The fractional slot counts whatever its draw: one extra survey costs less than a missed review."""
    from .config import goal, roadmap_targets
    from .fleet_capacity import roadmap_focus

    wid = getattr(getattr(w, "cfg", None), "wid", None)
    return bool(
        wid
        and not getattr(opts, "prs", ())
        and roadmap_only() in (None, "auto")
        and roadmap_targets() is None
        and goal() is None
        and roadmap_focus(wid, draw=False)  # round_scope makes the fractional slot's draw
    )


class _DeferredActivation:
    """`activate(worker.gh, worker.cfg)`, entered by the first `ensure()` and exited with the round."""

    def __init__(self, worker):
        self.worker, self.source = worker, worker.gh
        self._stack = contextlib.ExitStack()
        self._active = False

    def ensure(self):
        """True when this call activated the source."""
        if self._active:
            return False
        self._stack.enter_context(activate(self.worker.gh, self.worker.cfg))
        self._active = True
        return True


@contextlib.contextmanager
def deferred_activation(worker):
    """Run a native source's round with its activation deferred to work_units._activate_source."""
    pending = _DeferredActivation(worker)
    previous = getattr(worker, "source_activation", None)
    worker.source_activation = pending
    try:
        # Review membership and the signers are per forge (github._native), so the round is this
        # source's before it is activated.
        with deferring(worker.gh), pending._stack:
            yield pending
    finally:
        worker.source_activation = previous


def _continue_after_codex_pause(fn):
    @functools.wraps(fn)
    def wrapped(w, opts, *args, **kwargs):
        from .config import ClaimCollision
        from .work_units import NoEligibleWork, RoundOpts

        outer = isinstance(opts, RoundOpts) and opts.codex_authoring_pauses is None
        if outer:
            opts.codex_authoring_pauses = []
        try:
            return fn(w, opts, *args, **kwargs)
        except (NoEligibleWork, ClaimCollision):
            if pauses := getattr(opts, "codex_authoring_pauses", None):
                raise CodexAuthoringPaused(pauses[0]) from None
            raise
        finally:
            if outer:
                opts.codex_authoring_pauses = None

    return wrapped


@_continue_after_codex_pause
def run_round(w, opts, *, use_fleet_focus=True, priority_only=False):
    """One round across both sources. `priority_only` offers only the landing tier that leads
    everywhere (automatic bump work and priority-labelled reviews) and never authors."""
    import os

    from .config import ClaimCollision
    from .survey import priority_labels
    from .work_units import NoEligibleWork, note_spent_budgets, want
    from .work_units import run_round as ordinary_round

    if use_fleet_focus and isinstance(getattr(opts, "unavailable_sources", None), list):
        # One outage cutoff across every source and landing tier; the unfocused fallback keeps it.
        opts.unavailable_sources.clear()
    if use_fleet_focus and isinstance(getattr(opts, "failed_branch_leases", None), set):
        opts.failed_branch_leases.clear()
    if use_fleet_focus and priority_labels() and _reviews_somewhere(w, opts) and _focus_slot(w, opts):
        # A focus slot's survey covers its area only, so a priority-labelled PR elsewhere would wait
        # for the other slots. Offer the leading tier across every area first, then the focus.
        try:
            return run_round(w, opts, use_fleet_focus=False, priority_only=True)
        except (ClaimCollision, NoEligibleWork, CodexAuthoringPaused) as error:
            # Nothing claimable there. Outages and pauses (an unavailable source after the round's
            # cutoff, an admission wait) propagate as they would from any round.
            log(f"Fleet roadmap focus: no claimable priority work outside the focus ({type(error).__name__})")
    observations = collect(w, opts, use_fleet_focus=use_fleet_focus)
    deduplicate(observations)
    for name, _, result in observations:
        if result.github_failed or result.dependency_wait:
            log(f"{name}: unavailable; " + "; ".join(result.errors))
        else:
            log(f"{name}: {result.n_open_nondraft} open PRs; {result.status_label_line()}")
            if note := priority_note(result):
                log(f"{name}: {note}")
            if result.detail_reads or result.detail_deferred:
                log(
                    f"{name}: review index refreshed with {result.detail_reads} read(s); "
                    f"{result.detail_deferred} PR(s) left unrefreshed for the next survey"
                )
            for error in result.errors:
                log(error)
            if note := getattr(result, "target_inventory_note", None):
                log(note)
    healthy = [
        (name, worker, result)
        for name, worker, result in observations
        if worker is not None and not result.github_failed and not result.dependency_wait
    ]
    from .config import SharedStateUnavailable

    waits = []
    for name, _, result in observations:
        if result.dependency_wait:
            if result.dependency_wait.get("actionable"):
                waits.insert(0, Die("; ".join(result.errors) + " — source configuration requires operator action"))
            else:
                waits.append(
                    SharedStateUnavailable("; ".join(result.errors) or f"{name} unavailable", result.dependency_wait)
                )
    for _, worker, result in healthy:
        note_spent_budgets(worker, result, opts)
    if not healthy:
        if waits:
            raise waits[0]
        raise NoProgress("all selected source surveys are unavailable")
    from .account_pressure import authoring_wait, count_account, report

    # Every healthy survey judges authoring against the account's open PRs on all project forges;
    # a forge this worker does not survey is read, and a failed survey's forge counts as unknown.
    # A priority-only pass never authors, so it neither counts nor reports.
    unknown_forges = {name for name, _, value in observations if value.github_failed or value.dependency_wait}
    account = {}
    if not priority_only:
        account = count_account(w, {name: result for name, _, result in healthy}, unknown=unknown_forges)
        report(account, healthy[0][2])
    executable = [(name, worker, result) for name, worker, result in healthy if name == "github" or opts.sandbox_host]
    if len(executable) != len(healthy):
        log("Forgejo agent rounds currently require host mode")
    random.shuffle(executable)
    from .config import ClaimCollision, GitHubUnavailable, SourceUnavailable
    from .survey import LANDING_TIERS, bump_prs, landing_tier, review_first_rank

    # A review-first worker (--review-first) offers re-reviews, then first reviews, on either forge
    # before any other PR work, and falls back to the landing order below when no review is
    # claimable. Automatic bumps still come first and overlap work last.
    review_first = os.environ.get("TAUCETI_REVIEW_FIRST") == "1"
    # While GitHub rejects an identity's content writes, a new GitHub review it would publish would
    # do its model work and then sleep in the publication pacer, holding this slot for up to an hour.
    # Offer those reviews after every other choice instead, so the slot repairs PRs or reviews on
    # Forgejo meanwhile. Each PR publishes as the account or the review App (review_app.routes), and
    # each has its own rejection window, so only the backed-off identity's reviews wait. Automatic
    # bumps keep their lead; with nothing else claimable the review still runs.
    held = None
    if any(name == "github" for name, _, _ in executable) and want(opts.only, "review"):
        from . import review_app
        from .github_transport import publication_backoff

        backoff = {False: publication_backoff(), True: review_app.publication_backoff()}
        for app, seconds in backoff.items():
            if seconds:
                who = review_app.app_login() if app else "the account"
                log(f"github: publication backoff for {who}, {int(seconds)}s; offering its reviews after other work")
        if any(backoff.values()):

            def held(worker, pr):
                repository = getattr(worker.gh, "review_repository", worker.gh.repo)
                return backoff[review_app.routes(repository, pr)] > 0

    # One choice per (landing tier, source), walked tier by tier across sources: a re-review on
    # either forge is offered before any fix, a fix before any first review (survey.LANDING_TIERS).
    choices = []
    for name, worker, result in executable:
        bumps = bump_prs(result)
        waiting = set()
        if held and name == "github":
            # A priority-labelled PR's review shares the bumps' tier but still waits: it could not
            # publish any sooner, and leads the waiting reviews once nothing else is claimable.
            waiting = {c.pr for c in result.reviewable.actionable if c.pr not in bumps and held(worker, c.pr)}
        publishable, unpublishable = result, None
        if waiting:
            # The review throttles judge the whole queue, so apply them before splitting it, as
            # ordinary_round would have once, and recompute what is left to wait.
            if not getattr(result, "_review_throttle_applied", False):
                from .work_units import throttle_review

                throttle_review(result, opts)
                result._review_throttle_applied = True
            waiting = {c.pr for c in result.reviewable.actionable} & waiting
        if waiting:
            publishable, unpublishable = (
                _with_reviews(result, [c for c in result.reviewable.actionable if c.pr not in keep])
                for keep in (waiting, {c.pr for c in result.reviewable.actionable} - waiting)
            )
        tiers = {}
        # Review is offered per forge: the account this worker publishes as there must sign.
        for stage in (stage for stage in AUTO_STAGES if want(opts.only, stage, getattr(worker, "gh", None))):
            for candidate in result.kind(stage).actionable:
                tiers.setdefault(landing_tier(stage, candidate, bumps), []).append(stage)
        for tier, tier_stages in tiers.items():
            tier_stages = list(dict.fromkeys(tier_stages))
            if waiting and "review" in tier_stages:
                reviews = [c.pr for c in result.reviewable.actionable if landing_tier("review", c, bumps) == tier]
                if any(pr in waiting for pr in reviews):
                    choices.append((tier, name, worker, unpublishable, ["review"], False, True))
                    if all(pr in waiting for pr in reviews):
                        tier_stages = [stage for stage in tier_stages if stage != "review"]
                        if not tier_stages:
                            continue
            if tier == 0 and "review" in tier_stages and len(tier_stages) > 1:
                # Bump repairs lead on every forge; tier-0 reviews (bumps' and priority-labelled
                # PRs') follow them, so one forge's priority review never overtakes another's bump.
                choices.append(
                    (tier, name, worker, publishable, [s for s in tier_stages if s != "review"], False, False)
                )
                tier_stages = ["review"]
            if review_first and tier > 0 and "review" in tier_stages and not review_first_rank("review", tier):
                choices.append((tier, name, worker, publishable, ["review"], True, False))
                tier_stages = [stage for stage in tier_stages if stage != "review"]
                if not tier_stages:
                    continue
            choices.append((tier, name, worker, publishable, tier_stages, False, False))
    complete = all(
        not value.github_failed
        and not value.dependency_wait
        and getattr(value, "target_authoring_available", getattr(value, "target_inventory_available", True))
        for _, _, value in observations
    )
    execution_failed = set()
    collisions = False
    # A forge preference (--prefer-forge) walks the preferred forge's landing tiers (rebases and
    # re-reviews, fixes, first reviews) before the other forge's, so a preferring worker reaches its
    # forge's fixes even while the other forge has re-reviews left. Automatic bumps still come first
    # on either forge (main outruns them), and overlap work still comes last on either forge.
    preferred = os.environ.get("TAUCETI_PREFER_FORGE")

    def order(item):
        tier, name, reviewing, unpublishable = item[0], item[1], item[5], item[6]
        band = 0 if tier == 0 else 2 if tier >= LANDING_TIERS["overlap-fix"] else 1
        # Review-first choices go re-reviews then first reviews; the preference orders forges inside each.
        return (
            unpublishable,
            band,
            band == 0 and item[4] == ["review"],
            not reviewing,
            tier if reviewing else 0,
            band == 1 and bool(preferred) and name != preferred,
            tier,
        )

    for tier, name, worker, result, tier_stages, _, unpublishable in sorted(choices, key=order):
        if name in execution_failed or (priority_only and (tier != 0 or unpublishable)):
            continue
        selected = dataclasses.replace(opts, only=tier_stages, landing_tier=tier)
        try:
            if name == "github":
                return ordinary_round(worker, selected, prepared_survey=result)
            # Activated only once a candidate passes the round's own host-local checks: most native
            # tiers end there (leases backing off, peers' claims), and activating reads the binding
            # and the live profile from the forge for every worker of a host at once.
            with deferred_activation(worker):
                return ordinary_round(worker, selected, prepared_survey=result)
        except (
            ClaimCollision,
            GitHubUnavailable,
            SourceUnavailable,
            NoEligibleWork,
            ForgeError,
            CodexAuthoringPaused,
        ) as error:
            if isinstance(error, GitHubUnavailable):
                waits.append(error)
            collisions |= isinstance(error, ClaimCollision)
            if not isinstance(error, (ClaimCollision, NoEligibleWork, CodexAuthoringPaused)):
                execution_failed.add(name)
            log(f"{name}: selected work deferred ({type(error).__name__}); checking the other source")
            continue
    if priority_only:
        # A source that is waiting is the focused round's to report; this pass only found nothing.
        raise (ClaimCollision if collisions else NoEligibleWork)("no claimable priority work")
    destination = os.environ.get("TAUCETI_NEW_PR_FORGE", "github")
    # Partial discovery cannot prove that a roadmap target is unclaimed on the
    # other source. Existing PR review/repair above remains available.
    inventory = [
        {"source": name, "pr": pr.number, "head": pr.head_oid, "targets": pr.work_targets}
        for name, _, result in healthy
        for pr in result.open_prs
        if pr.work_targets
    ] + [
        {"source": name, "pr": number, "head": head, "targets": targets}
        for name, _, result in healthy
        for number, head, targets in getattr(result, "lagging_targets", ())
        if targets
    ]
    authored = sum(count for count in account.values() if count is not None)
    # An account count unknown on any project forge never reads as room to author.
    counts_known = None not in account.values()
    if not counts_known and want(opts.only, "roadmap") and not opts.prs:
        log(
            "Roadmap authoring waits: "
            + ", ".join(f"{name} open-PR count unavailable" for name, n in sorted(account.items()) if n is None)
        )
    blocked = None
    for name, worker, result in executable:
        if (
            name == destination
            and name not in execution_failed
            and complete
            and want(opts.only, "roadmap")
            and not opts.prs
        ):
            if not counts_known or authored >= result.max_open_prs:
                blocked = authoring_wait(authored, result.max_open_prs, complete=counts_known)
                continue
            worker.cross_source_targets = inventory
            worker.target_sources = [other.gh for _, other, _ in healthy if other is not worker]
            selected = dataclasses.replace(opts, only=["roadmap"])
            if name == "github":
                return ordinary_round(worker, selected, prepared_survey=result)
            with contextlib.ExitStack() as stack:
                try:
                    stack.enter_context(activate(worker.gh, worker.cfg))
                except (SourceUnavailable, ForgeError) as error:
                    # The source's PR tiers may all have been declined on host records before
                    # activating it, so this can be its first activation: an outage found here
                    # leaves the fallbacks below as a failed tier would.
                    log(f"{name}: selected work deferred ({type(error).__name__}); checking the other source")
                    execution_failed.add(name)
                    continue
                return ordinary_round(worker, selected, prepared_survey=result)
    if (
        use_fleet_focus
        and want(opts.only, "roadmap")
        and any(getattr(result, "_round_scope", (False, False))[1] for _, _, result in healthy)
    ):
        log("Fleet roadmap focus: no available focused work; selecting global maintenance")
        return run_round(w, opts, use_fleet_focus=False)
    if waits:
        raise waits[0]
    if blocked and not collisions:
        raise NoEligibleWork(blocked)
    error = ClaimCollision if collisions else NoEligibleWork
    raise error("no eligible PR work on the selected forges")


def display_survey(cfg, gh, *, progress=None):
    """The dashboard shares discovery with the worker and preserves source labels."""
    from .work_units import RoundOpts, Worker

    worker = Worker(cfg, gh, ReviewState(cfg, gh), Counters(cfg), None, None)
    options = RoundOpts(only=[], agent="auto", work_model="auto", sandbox_host=True, dry_run=True)
    kwargs = {"progress": progress} if progress is not None else {}
    observations = collect(worker, options, display=True, **kwargs)
    deduplicate(observations)
    result = Survey(worker_id=cfg.wid, roadmap_only=roadmap_only() or "auto")
    result._umbrella = worker.umbrella
    result.github_failed = all(value.github_failed for _, _, value in observations)
    result.source_states = {}
    for name, _, value in observations:
        fallback = getattr(value, "inventory_fallback", False)
        result.source_states[name] = (
            "unavailable" if value.github_failed else "stale (open-PR count unknown)" if fallback else "available"
        )
        result.errors.extend(f"{name}: {error}" for error in value.errors)
        result.open_prs.extend(value.open_prs)
        if not fallback:  # a fallback listing's count is unknown, never a tally
            result._mine_open_prs.extend(value._mine_open_prs)
        if not value.github_failed and not getattr(value, "open_totals_complete", True):
            result._stale_totals = (*getattr(result, "_stale_totals", ()), name)
        result.n_open_nondraft += value.n_open_nondraft
        for stage in (
            "rebase",
            "review",
            "fix",
            "fix-ci",
            "bump",
            "lint-repair",
            "progress",
            "audit",
            "overlap-scan",
            "overlap-fix",
        ):
            result.kind(stage).actionable.extend(value.kind(stage).actionable)
            result.kind(stage).suppressed.extend(value.kind(stage).suppressed)
    from .constants import STATUS_LABELS

    result.status_labels = [
        (
            label,
            sum(total for _, _, value in observations for key, total, _ in value.status_labels if key == label),
            sum(mine for _, _, value in observations for key, _, mine in value.status_labels if key == label),
        )
        for label in STATUS_LABELS
    ]
    result.n_status_unlabeled = sum(value.n_status_unlabeled for _, _, value in observations)
    from .account_pressure import count_account

    failed = {name for name, _, value in observations if value.github_failed}
    healthy = {name: value for name, source, value in observations if source is not None and name not in failed}
    if progress is not None:
        progress("checking account PR counts")
    account = count_account(worker, healthy, unknown=failed) if healthy else {}
    # The combined survey holds every surveyed forge's own PRs; the dashboard's dials rescope those
    # and keep the other forges' counts, so an unknown one stays blocked. A Fleet-focused survey
    # counts every roadmap, which its focused rows do not hold: keep those totals as they are.
    # A surveyed forge whose own count is unknown (a fallback listing) stays unknown, as another
    # forge's would.
    counted = {name for name in healthy if account.get(name) is not None}
    if any(getattr(value, "_automatic_open_count", None) is not None for value in healthy.values()):
        result._automatic_open_count = sum(account[name] for name in counted)
    result.count_account({name: count for name, count in account.items() if name not in counted})
    result.next_auto_stage = next((stage for stage in AUTO_STAGES if result.kind(stage).actionable), None)
    if result.next_auto_stage is None and not result.roadmap_backpressure and not result.errors:
        result.next_auto_stage = "roadmap"
    return result


def publish_native_reviews(cfg, prs=()):
    """Retry publication of rendered native-forge review output before model admission."""
    from .source_publication import pending

    source = native_source(cfg)
    cfg = source_config(cfg, source)
    if source.anonymous_discovery:
        return False
    # Activating reads the binding and the live profile from Forgejo. Most rounds have no
    # review output waiting, and the fleet's rounds start together, so look locally first.
    root = cfg.state / "review-work"
    if not root.is_dir() or not any(not work.is_symlink() and work.is_dir() for work in root.iterdir()):
        return False
    with activate(source, cfg):
        return pending(source, cfg, numbers=prs)


def _with_reviews(survey, reviews):
    """A shallow copy of `survey` whose review queue is `reviews`; other work kinds are shared."""
    import copy

    selected = copy.copy(survey)
    selected.reviewable = dataclasses.replace(survey.reviewable, actionable=list(reviews))
    return selected
