"""tauceti_worker.constants — repo names, per-PR budgets, loop timing, rate-limit regexes, and the
agent/task tables."""

from __future__ import annotations

import hashlib
import os
import re
import signal

TAUCETI = os.environ.get("TAUCETI_REPO", "TauCetiProject/TauCeti")
BASE_BRANCH = os.environ.get("TAUCETI_BASE_BRANCH", "main")
LEAN_ROOT = os.environ.get("TAUCETI_LEAN_ROOT", "TauCeti")
ROADMAP_DIR = os.environ.get("TAUCETI_ROADMAP_DIR", "TauCetiRoadmap")

TAUCETI_OWNER = TAUCETI.split("/", 1)[0]  # base-repo owner: a bot PR is first-party iff its head lives here

ROADMAP = os.environ.get("TAUCETI_ROADMAP_REPO", "TauCetiProject/TauCetiRoadmap")

REVIEW = os.environ.get("TAUCETI_REVIEW_REPO", "TauCetiProject/TauCetiReview")

# The shared cooperative-claim namespace: a repository that holds nothing but `refs/tauceti-claims/*`
# leases, so operators can coordinate without anyone holding write access to canonical. Push access is
# granted automatically to the author of any merged TauCeti PR (canonical's `claims-access` workflow);
# until then a worker claims in its own fork instead. See github.claims_repo.
CLAIMS = os.environ.get("TAUCETI_CLAIMS_REPO", "TauCetiProject/tauceti-claims")


# Per-PR budgets (a PR can never churn forever).
MAX_FIX_ATTEMPTS = 3  # per-head: stop re-running the fixer on a commit it can't change (a stuck

# head never advances a review round, so CI's round cap can't catch it).
# The review-ROUND budget lives in CI now (TauCeti housekeeping closes a PR reviewed to its cap while
# still blocking). The worker no longer caps its own review rounds — it keeps reviewing on every new
# head until the PR merges or CI closes it — so every PR reaches a terminal state.
# Per PR and host: once review has sent this many other heads of a PR back for a fix, the fleet
# closes the PR if it maintains it (its own, or an adopted Forgejo author's) and otherwise stops
# offering it fix rounds. A worker that sees review approve a head (every rubric green) clears the
# count, so it only grows while review keeps asking for changes with no approval in between.
MAX_FIX_ROUNDS_WITHOUT_APPROVAL = 6
MAX_INFRA_REFUNDS = 20  # per-head: how many times a provider outage may hand an attempt back before
# the budget starts charging anyway. Not a cost control — the escalating loop back-off already caps
# retries at ~4/hour — but a stop on MISCLASSIFICATION: if some persistent, PR-specific failure ever
# matched the transient patterns, an uncapped refund would retry it forever.
# Per PR and host: review rounds that ERROR without completing a review (the engine can't produce a
# review at all) are retried with a back-off of REVIEW_ERROR_BACKOFF_S, doubling after each further
# error. At MAX_REVIEW_ERRORS the fleet closes the PR if it maintains it (its own, or an adopted
# Forgejo author's) and otherwise stops offering it review rounds. A completed review resets the count.
MAX_REVIEW_ERRORS = 6
REVIEW_ERROR_BACKOFF_S = 60 * 60

# The tauceti-review engine's exit status for "I stopped because the provider is unusable, and I
# posted nothing" (TauCetiReview `runner/review.py: PROVIDER_DOWN_EXIT`). It is a separate status
# precisely so this side can tell an outage from a review that failed on its own merits, and decline
# to charge a PR for it. Kept distinct from the numbers the engine returns for ordinary failure; if
# the engine ever renumbers, do_review would simply stop recognising the carve-out and go back to
# charging, which is the pre-existing behaviour rather than a new failure mode.
REVIEW_PROVIDER_DOWN_EXIT = 3

# Progress reporting (TauCetiProgress). Pinned by SHA, not a branch: the worker's generator and the
# merge gate in TauCetiRoadmap must run the SAME version, or the worker can emit headers the gate does
# not recognise and every report wedges. Bump this together with the two pins in
# TauCetiRoadmap/.github/workflows/progress-*.yml.
PROGRESS = os.environ.get("TAUCETI_PROGRESS_REPO", "TauCetiProject/TauCetiProgress")
PROGRESS_REF = os.environ.get("TAUCETI_PROGRESS_REF", "e6bb4e958a0f9c5130c500219bca63635310ba4c")
# A repaired tool gets a fresh error budget. Failures of an older pinned release must not
# permanently suppress progress after an upgrade; the attempt gap still limits retries.
# Keep the usual immutable SHA readable, and hash other refs so a branch name containing
# slashes cannot become a directory path. Mutable refs retain their budget until renamed.
_PROGRESS_ERROR_REF = (
    PROGRESS_REF if re.fullmatch(r"[0-9a-f]{40}", PROGRESS_REF) else hashlib.sha256(PROGRESS_REF.encode()).hexdigest()
)
PROGRESS_ERROR_KEY = f"progress-err-{_PROGRESS_ERROR_REF}"
PROGRESS_TTL = int(os.environ.get("TAUCETI_PROGRESS_TTL", "600"))  # seconds a `due` verdict stays fresh
MAX_PROGRESS_ERRORS = 3  # consecutive failed progress rounds before backing off
PROGRESS_ATTEMPT_GAP = int(os.environ.get("TAUCETI_PROGRESS_GAP", "28800"))  # min seconds between attempts
# The `threshold` progress strategy has no cheap due-check, so the round's own `plan` is the poll.
# A poll that finds nothing waits for the time its table names, at least PROGRESS_TTL and at most this.
PROGRESS_POLL = int(os.environ.get("TAUCETI_PROGRESS_POLL", "3600"))
PROGRESS_MAX_OPEN = 2  # default for progress_max_open
# Set when this TauCetiProgress revision rejected the flags the strategy settings add to `plan`.
# Keyed by revision like the error counter, so a new pin is tried without anyone clearing a file.
PROGRESS_FLAGS_KEY = f"progress-plan-flags-{_PROGRESS_ERROR_REF}"
# Audit rounds (docs/audit-queue.md#audit-rounds): the attempt time and the run of failed rounds.
AUDIT_ATTEMPT_KEY = "audit-attempt-ts"
AUDIT_ERROR_KEY = "audit-err"
# Lines of a failing `tauceti-progress` subcommand echoed into the main log. The whole output is
# saved to a file regardless; this is only how much of it a reader sees without opening that file.
# Matches the 20 lines `agents.run_to_logfile` tails for the review engine.
PROGRESS_TOOL_TAIL = 20
# And a cap on each of those lines, because a line COUNT bounds nothing: a tool that dies without
# printing a newline emits one line, and that line was reaching both the main log and the exception
# message at its full length. Wide enough for a traceback's last line, which is the one that matters.
PROGRESS_TOOL_LINE = 500

MAX_REVIEW_CONTESTS = 10  # per-PR lifetime cap on author-contest re-reviews (no-bar: anyone may

# reply, so this bounds spend; separate from the review-round budget)
MAX_REVIEW_CONTESTS_PER_RUBRIC = 3  # per-rubric cap so one noisy thread can't starve the PR's budget

# Soft reviewer affinity: the publisher of the latest scoreboard gets first refusal on a new
# reviewable head (or an author contest) for twenty minutes. After that the unit returns to the shared
# fleet queue. Fixed fleet policy rather than an operator knob: reviewers must agree on the same grace.
REVIEW_AFFINITY_GRACE_S = 20 * 60

# Build affinity (build_affinity.py): a worker on the host that already built a PR gets first refusal
# on its next fix, fix-ci or rebase round for ten minutes, so the round starts from that worker's warm
# Lake store. Ten minutes keeps about two thirds of the decision 210 warm-start gain at a bounded delay.
FIX_AFFINITY_GRACE_S = 10 * 60

# Review candidates are drawn by an age-weighted lottery. One hour of waiting adds one unit of weight;
# cap at one day so old work is strongly preferred without making every worker converge deterministically
# on the single oldest PR.
REVIEW_AGE_SCALE_S = 60 * 60
REVIEW_AGE_CAP_S = 24 * 60 * 60

CONTEST_CLAIM_TTL = 3600  # seconds a 👀 on the contested reply claims an in-flight contest re-review.

# The claim lives on GitHub (a reaction on the reply comment), so it dedups
# ACROSS the fleet — unlike a per-worker counter, which can't coordinate
# between isolated stores. Removed once the round publishes; this TTL is only
# the backstop that frees a claim left by a worker that crashed mid-review.
CONTEST_CLAIM_EMOJI = "eyes"

MAX_CI_ATTEMPTS = 3  # per-head: stop trying to green a red-CI head

MAX_CI_PR_ATTEMPTS = 5  # per-PR lifetime backstop for red-CI fixing

MAX_REBASE_ATTEMPTS = 3  # conflict attempts per verified progress checkpoint; handoffs keep a per-PR cap

MAX_BUMP_ATTEMPTS = 3  # per-head: stop trying to green a red bump-mathlib head

MAX_BUMP_PR_ATTEMPTS = 5  # per-PR lifetime backstop for bump fixing across heads

BUMP_HEAD_PREFIX = (
    "bump-mathlib/" if TAUCETI == "TauCetiProject/TauCeti" else "bump-dependencies/"
)  # branch prefix the review bot opens its mathlib-bump PRs on
MAX_LINT_REPAIR_ATTEMPTS = 3  # per-head: stop trying to green a red lint-repair head
MAX_LINT_REPAIR_PR_ATTEMPTS = 6  # per-PR lifetime backstop for lint repair across heads
# Branch prefix of the repair PR TauCeti's daily full lint (.github/workflows/lint-full.yml) opens
# when main carries environment-lint violations that PR builds, which lint only changed modules,
# could not see.
LINT_REPAIR_HEAD_PREFIX = "lint-repair/"

# Backpressure: don't author into the selected roadmap scope while this many of our PRs in that scope
# are open.
MAX_OPEN_PRS = 32

# The status labels TauCeti's CI keeps on every open PR to track where it sits in the review pipeline.
# The survey counts open PRs into these buckets for the per-round "open PRs" line, in lifecycle order
# (a PR climbs CI -> review -> author fixes -> merge). `ci-failed` and `awaiting-author` are both
# author-action states, split because a red build is read in the build log and a changes request in
# the review threads. Fixed set: a new status label won't appear here
# until it is added, which keeps the line stable and its columns comparable round to round. These are
# not a partition — a PR carrying none of them lands in no bucket, and the roadmap/* area labels are a
# separate axis that this line ignores.
STATUS_LABELS = (
    "awaiting-CI",
    "awaiting-review",
    "review-in-progress",
    "ci-failed",
    "awaiting-author",
    "ready-to-merge",
)


# Loop timing. Env-overridable for tuning and tests.
POLL = int(os.environ.get("TAUCETI_POLL", "300"))  # seconds between quota checks while waiting

# Hard safety cap per round, against a hung agent or tool: the loop kills the round's whole process
# group and abandons it (nothing is checkpointed or continued). Work, including verification, is
# expected to finish inside the round, so this is set far above any healthy round, not as a budget.
ROUND_TIMEOUT = int(os.environ.get("TAUCETI_ROUND_TIMEOUT", "21600"))  # 6 h

# How long a loop-spawned round waits for its worker's round.lock before giving up without failure.
# Another worker's round briefly holds it while removing this worker's leftover worktree, and a round
# of a restarted loop can still be finishing.
ROUND_LOCK_WAIT = int(os.environ.get("TAUCETI_ROUND_LOCK_WAIT", "120"))

# Min gap after a PRODUCTIVE round. Short: the next round's own selection, claims and admission
# already pace the loop; decision 210 found the old 20 s cost about 50 slot-hours a day.
INTERROUND = int(os.environ.get("TAUCETI_INTERROUND", "2"))

# A managed worker's wrapper sends this to its loop driver (never to a round's process group) to
# request a graceful restart: the loop exits at its next round boundary, or at once between rounds.
DRAIN_SIGNAL = signal.SIGUSR1

EX_DOCUMENTATION_WAIT = 79  # Progress plan/facts deployment churn, without failed-round backoff
EX_NOPROGRESS = 75  # round did NO productive work (distinct from error=1 / success=0)
EX_ADMISSION_WAIT = 76  # Fleet capacity/API funding/queue/throughput wait, outside the round timeout
EX_GITHUB_WAIT = 77  # GitHub quota/publication recovery pause, without failed-round backoff
CLAIM_UNAVAILABLE_RETRY_S = 60  # pause after a claim namespace could not be read or written
EX_CLAIM_COLLISION = 81  # Peer owns the candidate; skip or briefly reselect, never failure backoff
EX_HALTED = 84  # Forge identity refused (wrong account, or a suspended or locked GitHub account); never retried
EX_AUTH_WAIT = 85  # Forge rejected the credential (401, or an ambiguous Forgejo 403); recheck with backoff
AUTH_WAIT_BASE = 60  # first recheck of a rejected credential, doubling per unanswered recheck
AUTH_WAIT_MAX = 900  # a fixed credential is picked up within this many seconds
IDENTITY_RECHECK_TTL = 300  # seconds one GitHub account check answers every round start on the host
REVIEW_HEAD_CHANGED_EXIT = 82  # Review command refused a superseded selection before inference
REVIEW_PREPARATION_WAIT_EXIT = 83  # Transport/host preparation failed before any paid review
REVIEW_PUBLICATION_SUPERSEDED_EXIT = 87  # Saved paid review superseded by a newer publication

BACKOFF_BASE = int(os.environ.get("TAUCETI_BACKOFF_BASE", "30"))  # first no-progress sleep (doubles each round)

BACKOFF_MAX = int(os.environ.get("TAUCETI_BACKOFF_MAX", "900"))  # cap on the escalating sleep (15 min)

# The escalating back-off exists because a no-op round must NOT re-cycle every INTERROUND seconds and
# re-hammer the API — the failure that ran ~700 no-op rounds against a rate-limited GitHub.

# GitHub REST rate-limit handling. We pace LLM quota carefully; GitHub's REST budget needs the same
# care, or a 403 mid-round throws away the agent's (expensive) work. Two layers:
#  - gh_run() waits IN PLACE for a rate limit to clear and retries (so a transient limit costs a pause,
#    not a lost round); only the round's hard cap bounds the wait.
#  - cmd_loop preflights core budget BEFORE launching a round (no hard cap there) — the right place to
#    wait out an hourly primary reset, and what keeps us from launching the review engine (whose own
#    diff fetch would 403) without enough budget to finish.
GH_MIN_BUDGET = int(os.environ.get("TAUCETI_GH_MIN_BUDGET", "200"))  # core requests a round needs to finish

GH_SECONDARY_BASE = 60  # first secondary-limit sleep when no Retry-After is given (then exponential)

# Transient GitHub failures: a 5xx from the API gateway, or a response that died mid-body. Distinct
# from a rate limit — nothing is throttling us, the request simply did not survive. The survey's
# opening `gh pr list` asks for statusCheckRollup over every open PR, which takes ~10s server-side and
# is answered with an HTTP 504 often enough to abort whole rounds. A retry a few seconds later almost
# always lands, so these get a short in-place retry (see gh_run) rather than costing a round.
# The open-PR survey that opens every round. It used to be one `gh pr list --limit 200` carrying
# statusCheckRollup, whose cost grew with the number of open PRs: at ~100 PRs it took ~10s server-side
# against a GraphQL gateway that gives up around 11, and past 200 PRs it would have started silently
# dropping the rest. The survey pages instead, so the cost of any ONE request is fixed by the page size
# no matter how large the project grows, and no page is anywhere near the gateway's patience.
OPEN_PR_PAGE = int(os.environ.get("TAUCETI_OPEN_PR_PAGE", "100"))  # PRs per request (GitHub's maximum)

OPEN_PR_MAX_PAGES = int(os.environ.get("TAUCETI_OPEN_PR_MAX_PAGES", "100"))  # refuse to loop forever

GH_TRANSIENT_TRIES = 3  # retries after a transient failure, then surface it

GH_TRANSIENT_BASE = 5  # first transient-failure sleep, doubling per retry (5s, 10s, 20s)

# The worker's own refusal of a read that replaces a failing state service (github_transport
# FALLBACK_*). It carries a short Retry-After and must never read as GitHub's hourly limit.
FALLBACK_PACING = "fallback read pacing"

_GH_PRIMARY_RE = re.compile(r"(?:API )?rate limit exceeded|rate limit.*exceeded", re.I)

_GH_SECONDARY_RE = re.compile(r"secondary rate limit|abuse detection", re.I)

# Each of these is the transport or the server failing, never a verdict about our request: a 5xx, a
# body that stopped arriving (gh reports the truncation as a JSON parse error), or a dropped
# connection. Deliberately narrow — a 4xx is an answer, and retrying one just repeats it.
# A GraphQL document that opens with `mutation` writes; anything else (a `query`, or the bare `{...}`
# shorthand) reads. Leading comments are skipped so a commented document is still classified by its
# operation.
_GQL_MUTATION_RE = re.compile(r"\A\s*(?:#[^\n]*\n\s*)*mutation\b")

_GH_TRANSIENT_RE = re.compile(
    r"HTTP 5\d\d|unexpected end of JSON input|connection reset by peer|i/o timeout|TLS handshake timeout",
    re.I,
)


# Claims / scoreboard cache.
CLAIM_TTL_S = int(os.environ.get("CLAIM_TTL", "1500"))  # 25 min lease; expires if a worker stops heartbeating

CLAIM_HEARTBEAT_S = int(os.environ.get("CLAIM_HEARTBEAT", "300"))  # renew every 5 min while the agent runs

SBCACHE_TTL = int(os.environ.get("TAUCETI_META_TTL", "120"))  # seconds a cached scoreboard meta stays fresh

# How long a cached comment read may be served on the strength of the PR's `updatedAt` alone (see
# ReviewState.observe). Nothing about a PR's comments can change without GitHub bumping that clock —
# measured over 179 in-place scoreboard edits, none landed newer than their PR's `updatedAt` — with the
# one exception it cannot express: a DELETED comment leaves no timestamp behind. This backstop is the
# bound on that blind spot, so a deleted or forged scoreboard is refetched within half an hour even
# though nothing announced it. Deliberately not "until the next reset": a heuristic we cannot verify
# gets a ceiling. A read served under this rule is `assumed`, never `fresh`, and cannot authorize a
# mutation; see dispatch()'s revalidation of the one PR a round acts on.
SBCACHE_BACKSTOP_S = int(os.environ.get("TAUCETI_META_BACKSTOP", "1800"))

COMMENTS_MEMO_S = 5  # in-memory window over which one survey pass coalesces its issue-comment fetches

# A worker that counts signers' scoreboards only must learn, for each board the shared survey
# reports without a signing author, whether a signer posted it (ReviewState._signed_from_facts). The
# host keeps each answer until the PR changes, so this bounds how fast a new host or a new signer
# set catches up and how many rechecks a pass makes: a read took 0.7-3 s in December 2026 and a
# survey reported about 1,700 boards.
SIGNED_BOARD_READS_PER_PASS = 100
SIGNED_BOARD_RECHECK_S = 6 * 3600  # an answer on an unchanged PR is asked again; see _signed_from_facts

# Native source surveys list every open PR once and classify every one of them from the host-shared
# review-state index (review_state.shared_index_root), reading only the PRs whose (updatedAt, head)
# the index does not yet describe. One worker refreshes at a time; a peer waits at most this long for
# the refresh lock before classifying from the index as it stands.
REFRESH_LOCK_WAIT_S = 900
# How long one worker may hold the refresh lock. A read takes 0.7-3 s, so this covers a few hundred
# reads; every connection the refresher opens ends by then (net_connect.deadline), no read starts
# after it, and the next survey continues the refresh. Well inside REFRESH_LOCK_WAIT_S, so a waiting
# peer gets the lock rather than giving up on it.
REFRESH_DEADLINE_S = 300
# Consecutive failed reads that end a refresh: the source is unavailable, so stop rather than fail
# once per PR. The next survey continues.
REFRESH_FAILURE_LIMIT = 3
# Ambiguous owned mergeability checks per automatic survey. Each is a Git fetch, not a review-state
# read, so it stays small; explicit `--pr` targets are always checked.
MERGEABILITY_CHECKS = 4

# How long a native source's discussion and review-thread observation, keyed on the PR's
# (updatedAt, head), may answer survey triage. Forgejo does not move updatedAt for comment edits or
# deletions, so this bounds that blind spot. Such reads are `assumed`, never `fresh`; dispatch
# re-reads the selected PR before acting on it.
SOURCE_FACTS_TTL = int(os.environ.get("TAUCETI_SOURCE_FACTS_TTL", str(6 * 3600)))

# Agents.
OPENROUTER_MODELS = {
    "deepseek": os.environ.get("DEEPSEEK_MODEL", "deepseek/deepseek-v4-pro"),
    "minimax": os.environ.get("MINIMAX_MODEL", "minimax/minimax-m3"),
}

AGENT_NAMES = {
    "codex": "Codex",
    "claude": "Claude Code",
    "agy": "Antigravity",
    "kiro": "Kiro",
    "grok": "Grok",
    "deepseek": "DeepSeek",
    "minimax": "MiniMax",
    "pi": "Pi",
}

# Reproducible authoring defaults. Provider selection remains quota-driven; once
# selected, host and bubble launchers consume this exact model/effort profile.
# Claude reviews share this default; other review models follow the review engine's policy.
CODEX_AUTHORING_FALLBACK_MODELS = ("gpt-6.1-sol", "gpt-6-luna")
CLAUDE_AUTHORING_FALLBACK_MODELS = ("claude-sonnet-5-6", "claude-opus-5-5")
AGY_AUTHORING_FALLBACK_MODELS = ("gemini-4-neon-high", "gemini-helium-high")
# A model entitlement normally changes only when an account's subscription changes. Keep the
# side-effect-free access probe out of every round while still noticing an upgrade promptly.
CODEX_MODEL_ACCESS_TTL = 3600
CLAUDE_MODEL_ACCESS_TTL = 3600
# The oldest Codex CLI that serves the default Codex model below (`minimal_client_version` in Codex's
# model catalog). An older client can be refused with the same error as an account without the model.
CODEX_DEFAULT_MODEL_MIN_CLI = "0.166.0"
AUTHORING_DEFAULTS = {
    # Prefer flagship Sol for authoring. A cached preflight probe walks CODEX_AUTHORING_FALLBACK_MODELS
    # (gpt-6.1-sol, then gpt-6-luna) only when Codex confirms that a higher model is unavailable to the
    # current subscription.
    "codex": ("gpt-6.2-sol", "high"),
    # Pin Claude authoring and reviews to an exact model, not the moving opus alias.
    # The review engine must price a new model first, so update TauCetiReview before this default.
    "claude": ("claude-opus-5-6", "high"),
    # Pin Antigravity authoring and reviews to an exact model id on subscription quota; agy model
    # IDs encode reasoning tiers directly and gemini-pro-orchestrator-neon rejects --effort, so
    # default effort is None (explicit --author-effort still forwards --effort when set).
    "agy": ("gemini-pro-orchestrator-neon", None),
    # Never use Kiro's Auto router. Operators can select another exact entitled
    # id (for example claude-opus-5) with the existing --author-model flag.
    # Kiro does not serve gpt-6-sol yet (https://kiro.dev/changelog/models/).
    "kiro": ("gpt-5.6-sol", "high"),
    "pi": (None, "high"),
    # Grok Build CLI (explicit-only, host-mode authoring).
    "grok": ("grok-4.7", "high"),
}

PI_THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
PI_TASKS = frozenset({"roadmap", "fix", "fix-ci", "rebase", "bump", "lint-repair"})
PI_RUN = os.environ.get("PI_RUN", os.path.expanduser("~/.claude/skills/pi/scripts/run.sh"))

# $TAUCETI_CLAUDE_CMD overrides the `claude` executable for host rounds (a sandbox wrapper, a
# differently-named build, ...); it's split as a shell word list and the standard
# -p/--model/--permission flags are still appended. Matches PI_RUN / $TAUCETI_BUBBLE /
# $TAUCETI_CODEX_MODEL. (Bubble rounds run claude inside the container, so this is host-mode only.)
CLAUDE_CMD = os.environ.get("TAUCETI_CLAUDE_CMD", "claude")

# $TAUCETI_AGY_CMD overrides the `agy` executable for host rounds and usage queries.
AGY_CMD = os.environ.get("TAUCETI_AGY_CMD", "agy")

# $TAUCETI_GROK_CMD overrides the `grok` executable for host rounds.
GROK_CMD = os.environ.get("TAUCETI_GROK_CMD", "grok")


# Task taxonomy. Every task drives a model; merge/abandon/dedup housekeeping lives in the repo's CI now.
# `progress` writes the per-roadmap STATUS.md / PROGRESS.md reports in TauCetiRoadmap.
ALLOWED_TASKS = [
    "rebase",
    "review",
    "fix-ci",
    "fix",
    "bump",
    "progress",
    "roadmap",
    "lint-repair",
    "overlap-scan",
    "overlap-fix",
]

EXPLICIT_TASKS = ("security-audit",)
# Kinds a worker runs only when its configuration turns them on (`audit`: config.audits_enabled).
# They have no dashboard key; `--only` names them like any other kind.
CONFIGURED_TASKS = ("audit",)
WORK_TASKS = [*ALLOWED_TASKS, *CONFIGURED_TASKS, *EXPLICIT_TASKS]

# Priority for an unrestricted round. Resolve conflicts and adapt a broken Mathlib bump first, then
# honor the project's globally paced progress reporting. The worker's fix/CI maintenance remains
# ahead of fleet-wide reviews so author-action work cannot be starved by unrelated reviews. Roadmap
# is the final fallback and is handled separately after these stages. The durable attempt breaker
# keeps a stuck or rejected progress report from burning every round.
AUTO_STAGES = (
    "rebase",
    "bump",
    "lint-repair",
    "progress",
    "audit",
    "fix-ci",
    "fix",
    "review",
    "overlap-fix",
    "overlap-scan",
)

# The work units that act on an EXISTING pull request, and so are the ones `--pr` can target. The
# others write reports, investigate Mathlib commits or open new PRs. They carry a
# pr=0 candidate, which is why no `--pr` value is allowed to be 0.
PR_TASKS = ("rebase", "bump", "lint-repair", "fix-ci", "fix", "review")

# The "#" shown in the survey table IS the key you press in the TUI to run one round of that kind.
# ALLOWED_TASKS deliberately stays the stable display/key order; AUTO_STAGES is the unrestricted
# runtime priority. Keeping those concepts separate avoids silently rebinding established digit keys.
KIND_KEYS = {key: name for key, name in zip("1234567890", ALLOWED_TASKS, strict=True)}

KIND_BY_NAME = {name: num for num, name in KIND_KEYS.items()}  # "rebase" -> "1", ...

# Every mode runs a MODEL on third-party content, so each is eligible for the bubble sandbox
# (opt in with --bubble; the host is the default).
SANDBOX_DEFAULT = {t: True for t in WORK_TASKS}
# `progress` is the exception: there is no untrusted checkout to confine. It needs `gh` against
# TauCetiRoadmap (the bubble proxy is scoped to TauCeti) and the model is handed bounded text rather
# than a working tree to roam. Its remaining exposure — merged PR descriptions reaching the model — is
# bounded by the merge gate, which only ever admits two markdown files in one directory.
SANDBOX_DEFAULT["progress"] = False
SANDBOX_DEFAULT["audit"] = False  # like progress: bounded text in, one answer file out
SANDBOX_DEFAULT["overlap-scan"] = False  # host investigation; publication stays outside the model


AGENTS = ["auto", "codex", "claude", "agy", "kiro", "grok", "deepseek", "minimax"]
