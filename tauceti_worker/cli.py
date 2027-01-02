"""tauceti — the Tau Ceti worker.

Bare `tauceti` opens a dashboard + launcher; `tauceti work [--loop]` does the work
(one round, or the driver loop); `tauceti status` prints the read-only survey.

The worker acts on TauCetiProject/TauCeti as the authenticated `gh` account, and
treats that account's own PRs as the ones it tends. Each round does exactly ONE unit
of work, chosen in priority order: rebase → bump → lint-repair → progress → fix-ci → fix → review → overlap-fix → overlap-scan → roadmap.
Work of any of those kinds on an automatic Mathlib bump PR comes before all other work.
The `bump` step adapts a red bump-mathlib PR (the review bot opens those; the worker
never authors a bump). Merging, abandoning, and de-duplicating PRs is the repo's CI,
not the worker.

(This module is the CLI entry point; `argparse` shows this docstring as `tauceti --help`.)"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import os
import re
import signal
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

from .activity_attribution import archive_root
from .agents import (
    BUBBLE_MIN_VERSION,
    BUBBLE_REPO,
    KIRO_BUBBLE_MIN_VERSION,
    AuthoringProfile,
    BuildCacheWait,
    _agy_keyring_lookup,
    _agy_source_auth_dir,
    _read_agy_oauth_token,
    _resolve_agy_bubble_binary,
    bubble_cmd_is_disposable,
    bubble_supports_allow_domain,
    bubble_supports_allow_push,
    bubble_supports_github_account,
    bubble_supports_lake_cache_service,
    bubble_version_meets_minimum,
    ensure_fork_proxy_current,
    grok_credential,
    grok_process_env,
    installed_bubble_version,
    isolate_home,
    pi_executable,
    pin_pi_installation,
    resolve_authoring_profile,
    run_in_bubble,
    tauceti_cache_unreachable_reason,
)
from .budget import BudgetError
from .budget_cli import add_budget_parser, cmd_budget
from .claude_api import api_mode, configure_api
from .cli_flags import add_doctor_flags, add_github_account_flag, add_source_flags
from .config import (
    EXTRA_ROADMAP_PROMPT_MAX_CHARS,
    PROGRESS_STRATEGIES,
    AdmissionUnavailable,
    AuthenticationWait,
    ClaimCollision,
    Config,
    Die,
    GitHubUnavailable,
    Halted,
    NoProgress,
    ProgressPreparationUnavailable,
    acquire_slot,
    audits_per_day,
    auto_assign_wid,
    extra_roadmap_prompt,
    goal,
    is_git_url,
    legacy_project,
    log,
    one_line,
    own_branches,
    progress_max_open,
    progress_strategy,
    roadmap_only,
    roadmap_targets,
    sanitize_wid,
    security_audit_problem,
    set_log_file,
    validate_extra_roadmap_prompt,
    validate_progress_strategy,
    warn_red,
)
from .constants import (
    AGENTS,
    ALLOWED_TASKS,
    CLAIMS,
    CONFIGURED_TASKS,
    EX_ADMISSION_WAIT,
    EX_AUTH_WAIT,
    EX_CLAIM_COLLISION,
    EX_DOCUMENTATION_WAIT,
    EX_GITHUB_WAIT,
    EX_HALTED,
    EX_NOPROGRESS,
    EXPLICIT_TASKS,
    OPENROUTER_MODELS,
    PI_TASKS,
    PI_THINKING_LEVELS,
    PR_TASKS,
    PROGRESS_MAX_OPEN,
    TAUCETI,
    WORK_TASKS,
)
from .cost_model import analyze as analyze_costs
from .cost_model import (
    analyze_review_archive,
    current_ci_model,
    infrastructure_model,
    loc_cost_model,
    measured_ai_model,
)
from .cost_model import format_report as format_cost_report
from .github import (
    GH_INSTALL_URL,
    GH_MIN_VERSION,
    WORKFLOW_SCOPE_REFRESH,
    GitHub,
    format_version,
    gh_too_old,
    gh_version,
    pin_github_account,
    shared_claims_granted,
    token_scopes,
    workflow_scope_missing,
)
from .identity import (
    await_credentials,
    clear_halt,
    halt_file,
    refuse_if_halted,
    send_halt,
    take_halt_channel,
    write_halt,
)
from .loop import cmd_loop, resolve_work_model
from .paths import HERE, ensure_ssl_cert_file, legacy_data_root
from .quota import (
    PACE_PROVIDERS,
    Provider,
    Quota,
    _claude_keychain_creds,
    _safe_exists,
    claude_agent_credential_route,
    claude_dir,
    claude_usage_configuration_problem,
    claude_usage_credentials,
    claude_usage_identity_verified,
    codex_dir,
    effective_pace_specs,
    normalize_claude_usage_credentials,
    pace_env,
    parse_pace_curve,
)
from .review_state import ReviewState
from .round import Claims, RoundContext, cmd_heartbeat
from .runtime_status import report_failure, report_runtime
from .survey import Counters, survey
from .tui import cmd_tui, render_survey
from .usage import kiro_data_dir, usage_snapshot
from .work_units import RoundOpts, Worker, _bubble, raise_on_account_mismatch, run_round, want
from .worker_manager import WorkersError, add_workers_parser, cmd_managed_runner, cmd_workers

# ============================================================================
# CLI
# ============================================================================

WORK_EPILOG = """\
the cascade (priority order; a round does the first that applies):
  rebase    bring our open PRs up to date with their base branch
  bump      adapt a red bump-mathlib PR (the worker never authors one)
  lint-repair  fix what TauCeti's daily full lint found on main, on its red lint-repair PR
  progress  write a roadmap's STATUS.md / PROGRESS.md report (globally paced at 8h, or per
            roadmap with --progress-strategy threshold)
  audit     assess one goal section and open the assessment PR (only with --audits)
  fix-ci    fix red CI on one of our PRs
  fix       address review feedback on one of our PRs
  review    review an open PR (runs the tauceti-review engine)
  overlap-fix   adopt Mathlib APIs identified by labelled overlap issues
  overlap-scan  investigate consecutive Mathlib commits up to Tau Ceti's pin
  roadmap   open a new PR for a roadmap item

  With no --only a round walks the whole cascade; --only pins it to a subset,
  --skip drops a subset (and the two combine by subtraction). --pr narrows the
  same round to named pull requests: it filters what the round would already
  have done, so progress, roadmap, and overlap phases drop out.

examples:
  tauceti work                          one round: auto agent, on the host
  tauceti work --loop                   the driver: keep picking the best job
  tauceti work --loop --only review     a focused reviewer
  tauceti work --loop --skip roadmap    the whole cascade except authoring new PRs
  tauceti work --pr 412                 whatever the cascade wants to do to PR #412
  tauceti work --pr 412,415 --only review,fix   only those two PRs, only those two units
  tauceti work --only roadmap --roadmap-only ReductiveGroups
  tauceti work --loop --roadmap-only GRH   an umbrella: every area one goal needs
  tauceti work --loop --not-full-quality   quality-pass checks Q1, Q2 and Q5 only, not all five
  tauceti work --loop --roadmap-skip OneParameterSemigroups   leave that area to other workers
  tauceti work --only roadmap --extra-roadmap-prompt "Work on the material relevant to Higher Topos Theory"
  tauceti work --only review --agent claude --bubble
                                        review with Opus inside the Bubble sandbox
  tauceti work --dry-run                show what it WOULD do; act on nothing

multiple workers (share a host and coordinate through GitHub; a distinct id namespaces each):
  tauceti work --loop                   auto-assigns worker1, worker2, ... per terminal
  tauceti work --loop --worker-id alice --only review
  tauceti work --loop --worker-id bob   --only roadmap

environment (each flag overrides its matching variable; full reference linked below):
  TAUCETI_AGENT          default for --agent
  TAUCETI_WORKER_ID      pins the worker id (else `work` auto-assigns worker1, worker2, ...)
  TAUCETI_ROADMAP_ONLY   single roadmap area or umbrella (unset = a fresh random area each round; "" = the agent chooses)
  TAUCETI_ROADMAP_SKIP   comma-separated roadmap areas to exclude from selection
  TAUCETI_PROGRESS_STRATEGY / _MAX_OPEN / _SKIP   defaults for the --progress-* flags
  TAUCETI_ALL_ROADMAPS=1 same as --all-roadmaps
  TAUCETI_EXTRA_ROADMAP_PROMPT   extra guidance for roadmap rounds; default for --extra-roadmap-prompt
  TAUCETI_ROADMAP_TARGETS        operator target list for roadmap rounds; default for --roadmap-targets
  TAUCETI_ROADMAP_TARGETS_FALLBACK=1   same as --roadmap-targets-fallback
  TAUCETI_GOAL / TAUCETI_GOAL_ONLY   defaults for --goal and --goal-only
  TAUCETI_AUDITS / TAUCETI_AUDITS_PER_DAY   defaults for --audits and --audits-per-day
  TAUCETI_AUDIT_GOALS    comma-separated goals audit rounds queue sections from (default: every goal)
  TAUCETI_ROADMAP_LISTS_REF      roadmap branch to read instead of the default branch (fresher generated lists)
  TAUCETI_PR             comma-separated PR numbers; default for --pr
  TAUCETI_QUOTA_CMD      default for --quota-cmd
  TAUCETI_PACE           pacing curve "t:b,..." (default = 60:40); see --pace
  TAUCETI_PACE_CLAUDE / _CODEX   pacing curve for one provider's windows (default = TAUCETI_PACE)
  TAUCETI_AUTHORING_CODEX_MODEL / _EFFORT   exact Codex authoring profile
  TAUCETI_AUTHORING_CLAUDE_MODEL / _EFFORT exact Claude authoring profile
  TAUCETI_AUTHORING_PI_PROVIDER / _MODEL / _EFFORT  host Pi authoring profile
  TAUCETI_STREAM=1       same as --stream
  TAUCETI_AUTO_REFRESH=1 same as --auto-refresh (renew an expired Claude token; see --auto-refresh)
  TAUCETI_CODEX_AUTO_REFRESH=1  renew an expired Codex token (only if nothing else uses auth.json; docs/quota.md)
  TAUCETI_CODEX_REFRESH_PLANS  comma-separated Codex plans that may be renewed beyond the built-in list (see docs/quota.md)
  TAUCETI_CLAUDE_USAGE_CREDENTIALS  a second Claude login read for usage only (agents on a setup-token)
  TAUCETI_FULL_QUALITY=0 same as --not-full-quality (unset or 1: every quality-pass check, the default)
  TAUCETI_ACCOUNT        default for --account (require a specific Codex account)
  TAUCETI_GITHUB_ACCOUNT default for --github-account (select the GitHub login)
  TAUCETI_OVERLAP_BATCH_COMMITS  commits per scan session (default 160)
  TAUCETI_OVERLAP_RECLAIM_DAYS   reclaim overlaps whose contributor fix PR stalled this long (default 5; 0 off)
  TAUCETI_OVERLAP_SNAPSHOT_PRUNE_HOURS  hours before unpinned overlap source snapshots are removed (default 24)
  TAUCETI_MAX_OPEN_PRS   open PR authoring cutoff (default 32)
  CLAUDE_CONFIG_DIR      Claude config/credential source (Bubble uses a private macOS handoff)
                         (account switching, where the creds live in a file)
  CODEX_HOME             Codex config/credential source; point it at a private directory to give
                         TauCeti its own Codex account without disturbing your interactive one

full reference:
  https://github.com/TauCetiProject/TauCetiWorker/blob/main/docs/reference.md
"""


def add_work_flags(p: argparse.ArgumentParser) -> None:
    add_source_flags(p)
    # Accepted and ignored: a loop driver from an older release may still pass them to a new child.
    p.add_argument("--recovery-only", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--recovery-agent", default=None, help=argparse.SUPPRESS)
    p.add_argument("--recovery-unpinned-profile", action="store_true", help=argparse.SUPPRESS)
    from .config import positive_integer

    p.add_argument(
        "--max-open-prs",
        type=positive_integer,
        default=None,
        help="open roadmap PR authoring cutoff (env TAUCETI_MAX_OPEN_PRS; default 32)",
    )
    p.add_argument(
        "--overlap-batch-commits",
        type=positive_integer,
        default=None,
        help="Mathlib commits per overlap-scan session (env TAUCETI_OVERLAP_BATCH_COMMITS; default 160)",
    )
    p.add_argument("--claude-billing", choices=["subscription", "api"], default="subscription")
    p.add_argument("--budget", action="store_true", help="admit Claude API sessions through shared local grants")
    p.add_argument("--anthropic-api-key-file", metavar="PATH", help="private API key file; otherwise ANTHROPIC_API_KEY")
    add_github_account_flag(p)
    p.add_argument(
        "--loop",
        action="store_true",
        help="run the driver: keep doing rounds (pacing against quota between them) "
        "instead of the default single round",
    )
    p.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="TASKS",
        help="restrict the round to these work units, a comma list of: "
        + ", ".join((*ALLOWED_TASKS, *CONFIGURED_TASKS, *EXPLICIT_TASKS))
        + " (default: walk the whole cascade)",
    )
    p.add_argument(
        "--skip",
        action="append",
        default=[],
        metavar="TASKS",
        help="drop these work units from the round (the inverse of --only); a comma list of "
        "the same names. Combines with --only by subtraction (--only review,fix --skip "
        "fix runs only review)",
    )
    p.add_argument(
        "--pr",
        action="append",
        default=[],
        metavar="N[,N...]",
        help="work only on these pull requests: a comma list (or repeated flag) of PR numbers. "
        "Filters what the round would already have done — it can never make a PR actionable that "
        "the survey passed over, and never bypasses claims, attempt budgets, or the review caps. "
        "Combines with --only by intersection; drops the two work units that name no existing PR "
        "(progress, roadmap), so a targeted round never falls through to unrelated work. When none of the named "
        "PRs are actionable the round says why, per PR, and stops. An empty or unreadable value is "
        "an error, never 'no targeting' (or $TAUCETI_PR)",
    )
    p.add_argument(
        "--agent",
        choices=[*AGENTS, "pi"],
        default=None,
        help="which agent to run: auto (Codex preferred, Opus fallback), codex, claude, "
        "agy (Antigravity CLI, exact model, subscription-paced, explicit-only), "
        "kiro (exact model, subscription credits), grok (Grok Build CLI, host authoring only), "
        "deepseek/minimax (pay-per-token OpenRouter), or pi (host only, requires --only). "
        "Kiro/Grok/OpenRouter/Pi are unpaced; "
        "agy/Kiro/Grok/OpenRouter/Pi are explicit-only "
        "(default: $TAUCETI_AGENT or auto)",
    )
    p.add_argument(
        "--provider",
        metavar="PROVIDER",
        help="Pi inference provider (required for --agent pi, or set TAUCETI_AUTHORING_PI_PROVIDER)",
    )
    p.add_argument(
        "--account",
        default=os.environ.get("TAUCETI_ACCOUNT"),
        metavar="EMAIL_OR_ID",
        help="require the agent's credential to be this account (email, or the workspace UUID "
        "`tauceti doctor` prints), and refuse to run otherwise. TauCeti never switches accounts; "
        "this only checks, and the error says how to switch. Codex only, so it needs an explicit "
        "--agent codex (or $TAUCETI_AGENT=codex). Defaults to $TAUCETI_ACCOUNT",
    )
    p.add_argument(
        "--author-model",
        default=None,
        metavar="MODEL",
        help="exact authoring model for an explicit --agent; overrides the provider-specific environment default. "
        "Pi requires this flag or TAUCETI_AUTHORING_PI_MODEL",
    )
    p.add_argument(
        "--author-effort",
        default=None,
        metavar="EFFORT",
        help="authoring reasoning effort for an explicit --agent; overrides the provider-specific environment default. "
        f"For Pi: {', '.join(PI_THINKING_LEVELS)} (default: high)",
    )
    p.add_argument(
        "--resolved-author-fallback-model",
        default=None,
        help=argparse.SUPPRESS,  # internal loop-parent -> isolated _round provenance handoff
    )
    p.add_argument(
        "--bubble",
        action="store_true",
        help="run eligible code and review agents inside the Bubble sandbox, with scoped "
        "credentials and network, instead of directly on the host. Progress reports remain "
        "on the host (default: run on the host)",
    )
    p.add_argument(
        "--host",
        action="store_true",
        help="DEPRECATED, now the default: the agent already runs directly on the host, so this "
        "is a no-op that only warns. Pass --bubble to run inside the sandbox instead",
    )
    p.add_argument(
        "--stream",
        action="store_true",
        help="stream the agent's (noisy) conversation log to the terminal; "
        "default redirects it to a file under logs/ and prints the path (or $TAUCETI_STREAM=1)",
    )
    p.add_argument(
        "--roadmap-only",
        dest="roadmap_only",
        default=None,
        metavar="AREA",
        help="for roadmap rounds, the single roadmap area to steer toward: a subdirectory of "
        "the TauCetiRoadmap repo. List them by opening the dashboard (bare `tauceti`) and "
        "expanding the roadmap row, or browse github.com/TauCetiProject/TauCetiRoadmap. "
        "Or an umbrella, a named set of areas defined by umbrellas/NAME.toml in that repo "
        "(docs/umbrellas.md): each round then authors in one member area drawn by weight and "
        "maintains PRs in all of them; an area of the same name wins. A name that is neither "
        "stops the worker at startup. "
        "Empty string = the agent chooses the area; omit entirely (and leave $TAUCETI_ROADMAP_ONLY "
        "unset) to pick a fresh random area each round. Both keep to the core roadmaps "
        "unless --all-roadmaps. Overrides "
        "$TAUCETI_ROADMAP_ONLY for this run",
    )
    p.add_argument(
        "--source",
        default=None,
        metavar="PATH_OR_URL",
        help="supplementary source material from a local Git repository directory or Git repository URL "
        "(checked-out/default HEAD) for a new roadmap PR. Requires the roadmap phase to be enabled and "
        "one specific --roadmap-only area; the source is mounted read-only in bubble mode and treated "
        "as non-definitive reference material",
    )
    p.add_argument(
        "--roadmap-skip",
        dest="roadmap_skip",
        default=None,
        metavar="AREA[,AREA...]",
        help="for roadmap rounds, a comma-separated list of roadmap areas to exclude from "
        "selection (so concurrent workers can divide the roadmap) — e.g. "
        "--roadmap-skip OneParameterSemigroups. Excludes them from the auto-random pick and the "
        "all-areas case; --roadmap-only takes precedence if it names a skipped area. Overrides "
        "$TAUCETI_ROADMAP_SKIP for this run",
    )
    p.add_argument(
        "--progress-strategy",
        dest="progress_strategy",
        default=None,
        choices=PROGRESS_STRATEGIES,
        help="for progress rounds, how a report is found. Unset: TauCetiProgress's project-wide `due` "
        "check, then its default plan. `threshold`: no due check; the round runs `plan --strategy "
        "threshold`, which takes a roadmap on its own merged PRs and days since its last report, and "
        "waits for the time that plan names (at most $TAUCETI_PROGRESS_POLL seconds) when none "
        "qualifies. Needs a TauCetiProgress revision that has the strategy, as the default "
        "$TAUCETI_PROGRESS_REF does. "
        "Overrides $TAUCETI_PROGRESS_STRATEGY for this run",
    )
    p.add_argument(
        "--progress-max-open",
        dest="progress_max_open",
        type=positive_integer,
        default=None,
        metavar="N",
        help="under --progress-strategy threshold, plan no new report while N progress reports of "
        f"this account are open in the roadmap repository (default {PROGRESS_MAX_OPEN}). Overrides "
        "$TAUCETI_PROGRESS_MAX_OPEN for this run",
    )
    p.add_argument(
        "--progress-skip",
        dest="progress_skip",
        default=None,
        metavar="AREA[,AREA...]",
        help="for progress rounds, a comma-separated list of roadmap areas never to report on, passed "
        "to `plan` as --skip-area under either strategy. Overrides $TAUCETI_PROGRESS_SKIP for this run",
    )
    p.add_argument(
        "--all-roadmaps",
        dest="all_roadmaps",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="for roadmap rounds that choose their own area (no --roadmap-only, or an empty one), choose "
        "among every roadmap rather than only those whose metadata.toml sets core = true. An area, "
        "umbrella, target list or fleet focus is used as given either way. Sets $TAUCETI_ALL_ROADMAPS",
    )
    p.add_argument(
        "--roadmap-targets",
        dest="roadmap_targets",
        default=None,
        metavar="FILE",
        help="for roadmap rounds, an operator target list (docs/target-lists.md): milestones grouped "
        "by roadmap area, each with the items it needs first. Every round the worker takes one open "
        "item whose needs have landed, claims it, and hands it to the agent; with nothing eligible it "
        "authors nothing. --roadmap-only and --roadmap-skip narrow the areas it draws from. The file "
        "is re-read each round. Empty string = no list. Overrides $TAUCETI_ROADMAP_TARGETS for this run",
    )
    p.add_argument(
        "--roadmap-targets-fallback",
        dest="roadmap_targets_fallback",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="with --roadmap-targets: a roadmap round the list offers nothing (every open item done, in "
        "flight, claimed or waiting on its needs) authors as a worker without a list would, under "
        "--max-open-prs; the next round asks the list again. A list or pull requests that cannot be "
        "read still author nothing. Overrides $TAUCETI_ROADMAP_TARGETS_FALLBACK for this run",
    )
    p.add_argument(
        "--goal",
        dest="goal",
        default=None,
        metavar="NAME",
        help="for roadmap rounds, the target list goals/NAME-items.md of the roadmap repository, read each "
        "round from the roadmap checkout that round uses, and taken like --roadmap-targets. When no item "
        "is eligible the round authors as under --roadmap-only in one of the areas the goal's items "
        "belong to (outside --roadmap-skip), unless --goal-only. A missing or unmarked file stops the "
        "round. Exclusive with --roadmap-targets. Empty string = no goal. Overrides $TAUCETI_GOAL",
    )
    p.add_argument(
        "--goal-only",
        dest="goal_only",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="with --goal, author only the goal's items: a round with none eligible authors nothing "
        "(or $TAUCETI_GOAL_ONLY=1)",
    )
    p.add_argument(
        "--self-tested",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="instruct source-changing agents to apply the self-tested label to eligible PRs after successful local verification",
    )
    # The quality pass is full by default. The two flags share a destination, so the last one given
    # wins, as with the --x/--no-x pairs; --no-full-quality is the older spelling of --not-full-quality.
    p.add_argument(
        "--not-full-quality",
        "--no-full-quality",
        dest="full_quality",
        action="store_false",
        default=None,
        help="have agents run only quality-pass checks Q1, Q2 and Q5 (the duplicate and proof-length checks) "
        "and write `declined — not run` on the others; by default they run all five. Sets $TAUCETI_FULL_QUALITY=0",
    )
    p.add_argument(
        "--full-quality",
        dest="full_quality",
        action="store_true",
        default=None,
        help="have agents run all five quality-pass checks. This is the default; the flag is kept so existing "
        "commands keep working, and overrides $TAUCETI_FULL_QUALITY=0 or an earlier --not-full-quality",
    )
    p.add_argument(
        "--audits",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="run audit rounds: assess goal sections and open assessment PRs (docs/audit-queue.md#audit-rounds; "
        "or $TAUCETI_AUDITS=1)",
    )
    p.add_argument(
        "--audits-per-day",
        type=int,
        default=None,
        metavar="N",
        help="assessments this account records in a day; 0 turns audits off (env TAUCETI_AUDITS_PER_DAY; default 30)",
    )
    p.add_argument(
        "--extra-roadmap-prompt",
        dest="extra_roadmap_prompt",
        default=None,
        metavar="TEXT",
        help="for roadmap rounds, extra guidance appended to the agent's prompt — e.g. "
        '--extra-roadmap-prompt "Work on the material relevant to Higher Topos Theory". It steers the '
        'choice of target within the designated roadmap (and of area under --roadmap-only ""); it '
        "cannot override --roadmap-skip, other contributors' claims, or the repository's rules. "
        f"At most {EXTRA_ROADMAP_PROMPT_MAX_CHARS} characters. Overrides $TAUCETI_EXTRA_ROADMAP_PROMPT for this run",
    )
    p.add_argument(
        "--roadmap-extra-identities",
        dest="roadmap_extra_identities",
        default=None,
        metavar="LOGIN[,LOGIN...]",
        help="additional GitHub logins, beyond your `gh auth` identity, whose registered "
        "intentions this worker should treat as its own (so it won't avoid targets they've "
        "claimed on the intentions board). Comma-separated. Overrides "
        "$TAUCETI_ROADMAP_EXTRA_IDENTITIES for this run",
    )
    p.add_argument(
        "--ignore-claims",
        dest="respect_claims",
        action="store_false",
        default=None,
        help="opt OUT of avoiding roadmap targets other contributors have claimed on the "
        "intentions board (claim-respect is on by default). Sets $TAUCETI_RESPECT_CLAIMS=false",
    )
    p.add_argument(
        "--own-branches",
        dest="own_branches",
        default=None,
        metavar="REGEX",
        help="maintain only pull requests whose head branch name the regular expression matches "
        "anywhere (re.search): rebase, fix, fix-ci, bump and lint-repair take no other, and only "
        "those of your own count toward --max-open-prs. For one login shared by several operators, "
        "e.g. --own-branches='-(alpha|beta)$' for the workers `alpha` and `beta`, since roadmap "
        "branches end in -<worker id>. Reviews are unaffected. Overrides $TAUCETI_OWN_BRANCHES for "
        "this run",
    )
    p.add_argument(
        "--no-reactions",
        dest="reactions",
        action="store_false",
        default=None,
        help="keep this worker's claim on an author contest off GitHub: instead of a 👀 on the "
        "contesting reply, the claim is a file that workers sharing this host's GitHub state "
        "directory honour. Sets $TAUCETI_REACTIONS=0",
    )
    p.add_argument(
        "--auto-refresh",
        dest="auto_refresh",
        action="store_true",
        default=None,
        help="renew this worker's Claude access token when it expires, instead of reporting Claude "
        "unavailable until a human runs `claude` again. ONLY safe when nothing else uses the same "
        "credential file: the refresh token is single-use, so an interactive `claude`, a second "
        "refresher, or a copy of the credential on another host can be logged out by the rotation. "
        "Off by default; sets $TAUCETI_AUTO_REFRESH=1 (inherited by loop children). Codex has its own "
        "opt-in, $TAUCETI_CODEX_AUTO_REFRESH=1",
    )
    p.add_argument(
        "--ignore-quota",
        dest="ignore_quota",
        action="store_true",
        help="ignore pacing and allow work through transient usage-telemetry outages; known exhaustion, "
        "credential rejection and malformed usage still block (needs an explicit --agent codex|claude)",
    )
    p.add_argument("--loop-paced", action="store_true", help=argparse.SUPPRESS)
    # Accepted for older loop parents; new rounds ignore this retired internal flag.
    p.add_argument(
        "--claude-bootstrap",
        dest="claude_bootstrap",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    # UNDOCUMENTED, expert use only: two throttles on WHEN a worker reviews (see throttle_review in
    # work_units.py). Suppressed from --help, and left out of the README and docs/reference.md on
    # purpose — a default worker must never need them, and an undocumented flag can be retired
    # without a deprecation. $TAUCETI_REVIEW_MIN_QUEUE / $TAUCETI_REVIEW_MIN_AGE give a managed
    # worker the same control through its `env` table, since workers.toml has a closed schema.
    p.add_argument("--review-min-queue", dest="review_min_queue", type=int, default=None, help=argparse.SUPPRESS)
    p.add_argument("--review-min-age", dest="review_min_age", type=int, default=None, help=argparse.SUPPRESS)
    p.add_argument(
        "--quota-cmd",
        default=os.environ.get("TAUCETI_QUOTA_CMD"),
        help="external command that decides agent availability, run as '<cmd> <agent>' "
        "(first stdout token = model to run; empty output or nonzero exit = wait); "
        "overrides the built-in pacer (or $TAUCETI_QUOTA_CMD)",
    )
    p.add_argument(
        "--pace",
        dest="pace",
        default=None,
        metavar="T:B[,T:B...]",
        help="pacing curve as `time%%:budget%%` control points, e.g. `0:10,50:70,90:90`: cap used%% at "
        "budget%% once time%% of the window has elapsed, linearly interpolated between points. An "
        "unspecified time 0 defaults to budget 0 and time 100 to budget 100. Default (unset) is "
        "`60:40` — 40%% of the quota through the first 60%% of a window, then a ramp to the full quota "
        "by the reset; `0:0,100:100` restores the plain used%% < elapsed%% rule. Overrides "
        "$TAUCETI_PACE for this run (inherited by loop children)",
    )
    for provider in PACE_PROVIDERS:
        p.add_argument(
            f"--pace-{provider}",
            dest=f"pace_{provider}",
            default=None,
            metavar="T:B[,T:B...]",
            help=f"pacing curve for {provider}'s windows only, in the form --pace takes; a provider "
            f"without one of its own follows --pace. Overrides ${pace_env(provider)} for this run "
            "(inherited by loop children)",
        )
    p.add_argument(
        "--worker-id",
        dest="worker_id",
        default=None,
        metavar="ID",
        help="run an independent worker under this name: it namespaces the worker's state, "
        "checkout, review store, and logs, and (for any id other than 'default') isolates "
        "its credential directories; on non-macOS hosts that includes a private $HOME. "
        "With neither this flag nor "
        "$TAUCETI_WORKER_ID, `work` auto-assigns the lowest free slot (worker1, worker2, "
        "...) so several terminals on one host coexist without hand-numbering",
    )
    p.add_argument(
        "--isolate-home",
        dest="isolate_home",
        action="store_true",
        help="force credential isolation for the 'default' worker id (a distinct id already implies it)",
    )
    p.add_argument(
        "--dry-run", dest="dry_run", action="store_true", help="survey + print the picker's decision; act on nothing"
    )
    p.add_argument(
        "--clear-halt",
        dest="clear_halt",
        action="store_true",
        help="print and remove this worker's halt.json, then exit. With --github-account (or --forgejo and "
        "$TAUCETI_FORGEJO_USER_ID), a wrong account or a suspended GitHub account writes that file, and "
        "the worker does not start while it exists (needs --worker-id)",
    )


def parse_only(values: list[str], flag: str = "--only") -> list[str]:
    """Flatten/validate a task flag (comma lists or repeats). Empty = the full cascade."""
    tasks: list[str] = []
    for v in values:
        for tok in v.replace(" ", "").split(","):
            if not tok:
                continue
            if tok not in (*ALLOWED_TASKS, *CONFIGURED_TASKS, *EXPLICIT_TASKS):
                raise SystemExit(
                    f"unknown {flag} task '{tok}' (valid: {', '.join((*ALLOWED_TASKS, *CONFIGURED_TASKS))})"
                )  # exit 1; argparse uses 2
            tasks.append(tok)
    return tasks


def resolve_tasks(only_vals: list[str], skip_vals: list[str]) -> list[str]:
    """Fold --only and --skip into one effective allow-list. With no --skip the --only list passes
    through unchanged (empty ⇒ the whole cascade); --skip materializes the complement in stable
    ALLOWED_TASKS order, so everything downstream — the loop child's argv, want(), the displayed
    --only — needs to know about `only` alone. Combining them subtracts:
    `--only review,fix --skip fix` ⇒ ['review']."""
    only = parse_only(only_vals, "--only")
    skip = set(parse_only(skip_vals, "--skip"))
    if not skip:
        return only
    allowed = set(only) if only else set(ALLOWED_TASKS)
    tasks = [t for t in (*ALLOWED_TASKS, *CONFIGURED_TASKS, *EXPLICIT_TASKS) if t in allowed and t not in skip]
    if not tasks:
        raise SystemExit("--only/--skip leave no work units enabled")
    return tasks


# A `--pr` token: an optional `#` and then digits, nothing else. Deliberately strict — see
# resolve_pr_targets on why a token it cannot read has to be an error rather than a skipped word.
PR_TOKEN_RE = re.compile(r"#?[0-9]+")


def resolve_pr_targets(values: list[str]) -> tuple[int, ...]:
    """Flatten/validate --pr (comma lists or repeated flags), falling back to $TAUCETI_PR.

    Three outcomes, and keeping them apart is the whole point:

      - NOTHING SUPPLIED (no flag, and $TAUCETI_PR unset or blank) ⇒ (), the untargeted round every
        ordinary invocation makes. A blank environment variable reads as unset here as it does
        everywhere else in this CLI, because that is what an unfilled `.env` or `env` table entry is.
      - SUPPLIED AND READABLE ⇒ the targets, de-duplicated in the order given. The round works down
        its own cascade rather than this list, so the order steers nothing; keeping it stable only
        makes the per-PR "why not" report read back the way it was typed.
      - SUPPLIED AND EMPTY OR UNREADABLE ⇒ SystemExit. `--pr ""`, `--pr ",,"` and `TAUCETI_PR=",,"`
        are the dangerous case: an operator who asked for targeting and got an unrestricted worker
        instead is the one outcome this flag must never produce, and under `--loop` it would be an
        unrestricted worker indefinitely. An explicit empty flag must not silently override a valid
        $TAUCETI_PR either.

    A token is `#?digits` and nothing else. A leading `#` is accepted because that is how a PR number
    is written everywhere else — in the round's own log lines, on GitHub, and in the sentence the
    operator just read — but internal whitespace is not: `--pr "4 12"` is a missing comma, and
    reading it as #412 would send real work at a different PR that may well be actionable.
    """
    supplied = list(values)
    where = "--pr"
    if not supplied:
        env = os.environ.get("TAUCETI_PR") or ""
        if not env.strip():
            return ()
        supplied, where = [env], "$TAUCETI_PR"
    out: list[int] = []
    for value in supplied:
        for raw in value.split(","):
            tok = raw.strip()
            if not tok:
                continue
            if not PR_TOKEN_RE.fullmatch(tok) or int(tok.lstrip("#")) <= 0:
                raise SystemExit(f"{where} value {tok!r} is not a pull request number")
            number = int(tok.lstrip("#"))
            if number not in out:
                out.append(number)
    if not out:
        raise SystemExit(
            f"{where} was given but names no pull request. Omit it to let the round pick its own "
            f"work; an empty target list must not quietly become an untargeted worker"
        )
    return tuple(out)


def raise_on_untargetable_tasks(prs: tuple[int, ...], only: list[str]) -> None:
    """Refuse `--pr` alongside a task selection that leaves no PR-bearing work unit enabled.

    `--pr roadmap` cannot be honoured in any reading: the roadmap authors a PR that does not exist
    yet, and a progress round writes a roadmap's generated reports. Silently doing nothing would be
    the round's answer, one no-progress back-off at a time; saying so at the CLI costs one command."""
    if prs and only and not any(t in PR_TASKS for t in only):
        raise SystemExit(
            f"--pr targets pull requests, but --only/--skip leave only {', '.join(only)} enabled and "
            f"none of those act on an existing PR (PR work units: {', '.join(PR_TASKS)})"
        )


def resolve_review_throttle(cli_value: int | None, env: str, flag: str) -> int:
    """One of the undocumented review throttles, as an effective non-negative integer: the flag wins,
    else the environment variable, else 0 (off). A malformed value fails loudly rather than silently
    reading as 'off' — a throttle that quietly does nothing is worse than no throttle."""
    if cli_value is None:
        raw = (os.environ.get(env) or "").strip()
        if not raw:
            return 0
        try:
            cli_value = int(raw)
        except ValueError:
            raise Die(f"${env} must be a non-negative integer (got {raw!r})") from None
    if cli_value < 0:
        raise Die(f"{flag} must be a non-negative integer (got {cli_value})")
    return cli_value


def resolve_agent(args) -> str:
    return getattr(args, "agent", None) or os.environ.get("TAUCETI_AGENT") or "auto"


def _pi_work_profile(args, agent: str, only: list[str]) -> AuthoringProfile | None:
    provider = getattr(args, "provider", None)
    if agent != "pi":
        if provider is not None:
            raise Die("--provider requires --agent pi")
        return None
    if getattr(args, "bubble", False):
        raise Die("--agent pi requires host mode and cannot be used with --bubble")
    if not parse_only(getattr(args, "only", [])) or not only:
        raise Die("--agent pi requires an explicit nonempty --only task selection")
    if unsupported := set(only) - PI_TASKS:
        raise Die(
            f"--agent pi does not support {', '.join(sorted(unsupported))}; choose from {', '.join(sorted(PI_TASKS))}"
        )
    return resolve_authoring_profile(
        agent,
        cli_provider=provider,
        cli_model=getattr(args, "author_model", None),
        cli_effort=getattr(args, "author_effort", None),
    )


def resolve_source(args, only: list[str]) -> str | None:
    """Validate and resolve --source after CLI roadmap overrides have reached the environment.

    A source is meaningful only when this invocation may author a roadmap PR and the target is pinned
    to one concrete roadmap area. Other phases may remain enabled: they simply ignore the source.
    Resolving it here also gives loop children a stable absolute path even if their cwd differs.
    """
    raw = getattr(args, "source", None)
    if raw is None:
        return None
    if only and "roadmap" not in only:
        raise SystemExit("--source requires the 'roadmap' phase to be enabled")
    area = roadmap_only()
    if area is None or area.strip().lower() in ("", "any", "auto"):
        raise SystemExit("--source requires a single roadmap area (use --roadmap-only AREA)")
    if not raw.strip():
        raise SystemExit("--source value must not be empty")
    if is_git_url(raw):
        return raw
    source = Path(raw).expanduser().resolve()
    if not source.exists():
        raise SystemExit(f"--source is neither a Git repository URL nor an existing Git repository directory: {source}")
    if not source.is_dir():
        raise SystemExit(f"--source local path must name a directory: {source}")
    if subprocess.run(["git", "-C", str(source), "rev-parse", "--git-dir"], capture_output=True, text=True).returncode:
        raise SystemExit(f"--source local directory is not a Git repository: {source}")
    return str(source)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="tauceti",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Run 'tauceti work -h' for work units and examples, or 'tauceti workers -h'\n"
        "for persistent workers. Guide and reference:\n"
        "  https://github.com/TauCetiProject/TauCetiWorker",
    )
    add_github_account_flag(p)
    add_source_flags(p)
    sub = p.add_subparsers(dest="cmd")
    from .verification import add_parser as add_verification_parser

    add_verification_parser(sub)
    activity = sub.add_parser("activity", help="read prepared local activity; never query GitHub")
    activity.add_argument("action", nargs="?", choices=("show", "refresh", "install-timer"), default="show")
    scope = activity.add_mutually_exclusive_group()
    scope.add_argument("--worker")
    scope.add_argument("--group", help="fleet machine ID, or local")
    activity.add_argument("--config", type=Path, help="worker configuration for observation-server credentials")
    activity.add_argument(
        "--backfill", action="store_true", help="refresh: import PR creation receipts since activity recording began"
    )
    activity.add_argument(
        "--history-root",
        type=Path,
        action="append",
        default=[],
        help=argparse.SUPPRESS,
    )
    activity.add_argument("--json", action="store_true")
    activity.add_argument("--inventory", action="store_true", help="read prepared PR identity inventory as JSON")

    cleanup = sub.add_parser("cleanup", help="reclaim disposable caches and expired diagnostics; local only")
    cleanup.add_argument("--all-data-roots", action="store_true", help="include retired Fleet data roots")
    cleanup_mode = cleanup.add_mutually_exclusive_group()
    cleanup_mode.add_argument("--dry-run", action="store_true", help="report eligible paths without changing files")
    cleanup_mode.add_argument("--install-timer", action="store_true", help="install hourly systemd user cleanup")
    cleanup.add_argument("--max-seconds", type=float, help="stop draining deletion work after this long")
    cleanup.add_argument("--fallback-marker", type=Path, help=argparse.SUPPRESS)

    purge = sub.add_parser("purge", help="remove all TauCetiWorker data for this user (run before uninstalling)")
    purge.add_argument("--yes", action="store_true", help="delete; without it, only print what would be removed")
    purge.add_argument("--config", action="store_true", help="also remove configuration (workers.toml, settings)")

    w = sub.add_parser(
        "work",
        help="do work: one round, or the driver loop with --loop",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Do one unit of work and exit, or pass --loop to run the driver. A round picks the\n"
        "first applicable job from the cascade (or from --only), paces subscription agents\n"
        "against your quota, and runs eligible code and review agents on the host or in Bubble.\n"
        "Progress-report rounds always run on the host.",
        epilog=WORK_EPILOG,
    )
    add_work_flags(w)

    overlap = sub.add_parser("overlap", help="initialize the shared Mathlib overlap cursor")
    add_github_account_flag(overlap)
    overlap_sub = overlap.add_subparsers(dest="overlap_cmd", required=True)
    init = overlap_sub.add_parser("init", help="create the cursor without overwriting existing state")
    init.add_argument("--mathlib-commit", required=True)
    init.add_argument("--worker-id", default="overlap-init")
    add_github_account_flag(init)

    s = sub.add_parser("status", help="read-only survey of available work + quota")
    s.add_argument("--json", action="store_true", help="emit the survey as JSON")
    s.add_argument("--worker-id", dest="worker_id", default=None)
    add_github_account_flag(s)
    add_source_flags(s)

    u = sub.add_parser("usage", help="read Kiro/OpenRouter credits without sending a model prompt")
    u.add_argument(
        "--provider",
        action="append",
        choices=["kiro", "openrouter"],
        help="provider to query (repeatable; default: both)",
    )
    u.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    u.add_argument(
        "--kiro-burn-rate",
        default=os.environ.get("TAUCETI_KIRO_BURN_RATE"),
        metavar="CREDITS_PER_ROUND",
        help="report estimated Kiro rounds remaining at this credit burn (observability only)",
    )
    u.add_argument(
        "--openrouter-burn-rate",
        default=os.environ.get("TAUCETI_OPENROUTER_BURN_RATE"),
        metavar="USD_PER_ROUND",
        help="report estimated OpenRouter rounds remaining at this USD burn (observability only)",
    )
    u.add_argument("--timeout", type=float, default=30.0, help="per-provider query timeout in seconds")

    c = sub.add_parser(
        "cost-model",
        help="estimate local agent, CI, and Lake-cache compute costs from available logs",
    )
    c.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    c.add_argument("--logs-dir", type=Path, default=legacy_data_root(HERE) / "logs", help="agent log root")
    c.add_argument(
        "--state-dir", type=Path, default=legacy_data_root(HERE) / "state", help="worker state/transcript root"
    )
    c.add_argument(
        "--review-data-dir",
        type=Path,
        default=None,
        help="TauCetiData checkout containing canonical review-run records "
        "(default: the shared review-data clone the workers update)",
    )
    c.add_argument(
        "--limit",
        type=int,
        default=0,
        help="analyze this many most-recent agent sessions; 0 means all (default: all)",
    )
    c.add_argument(
        "--ci-builds-per-pr",
        type=float,
        default=4.34,
        help="branch plus merge-queue builds per merged PR (measured default: 4.34)",
    )
    c.add_argument(
        "--ci-minutes-per-build",
        type=float,
        default=8.77,
        help="8-vCPU PR runner-minutes per build (measured default: 8.77)",
    )
    c.add_argument(
        "--main-ci-minutes",
        type=float,
        default=14.07,
        help="2-vCPU post-merge runner-minutes per PR (measured default: 14.07)",
    )
    c.add_argument(
        "--ci-fixed-weight",
        "--ci-fixed-minutes",
        dest="ci_fixed_weight",
        type=float,
        default=1.86,
        help="relative fixed/setup weight in a PR build (sample proxy: 1.86)",
    )
    c.add_argument(
        "--ci-touched-weight",
        "--ci-touched-minutes",
        dest="ci_touched_weight",
        type=float,
        default=5.44,
        help="relative candidate-build weight in a PR build (sample proxy: 5.44)",
    )
    c.add_argument(
        "--ci-repo-weight",
        "--ci-repo-minutes",
        dest="ci_repo_weight",
        type=float,
        default=1.47,
        help="relative repository-wide weight in a PR build (sample proxy: 1.47)",
    )
    c.add_argument(
        "--main-fixed-weight",
        "--main-fixed-minutes",
        dest="main_fixed_weight",
        type=float,
        default=3.42,
        help="relative fixed/setup weight in post-merge CI (sample proxy: 3.42)",
    )
    c.add_argument(
        "--main-touched-weight",
        "--main-touched-minutes",
        dest="main_touched_weight",
        type=float,
        default=1.15,
        help="relative candidate-build weight in post-merge CI (sample proxy: 1.15)",
    )
    c.add_argument(
        "--main-repo-weight",
        "--main-repo-minutes",
        dest="main_repo_weight",
        type=float,
        default=9.50,
        help="relative repository-wide weight in post-merge CI (sample proxy: 9.50)",
    )
    c.add_argument(
        "--pr-runner-usd-minute",
        type=float,
        default=0.022,
        help="comparison price for an 8-vCPU runner-minute (default: GitHub $0.022)",
    )
    c.add_argument(
        "--main-runner-usd-minute",
        type=float,
        default=0.006,
        help="comparison price for a 2-vCPU runner-minute (default: GitHub $0.006)",
    )
    c.add_argument(
        "--cache-objects",
        type=int,
        default=5787,
        help="objects in one complete TauCeti Lake cache map (measured default: 5787)",
    )
    c.add_argument(
        "--cache-gib",
        type=float,
        default=0.162,
        help="compressed bytes in one complete cache fetch, GiB (sample estimate: 0.162)",
    )
    c.add_argument(
        "--retained-cache-gib",
        type=float,
        default=1.9,
        help="estimated retained R2 cache size, GiB (local-history estimate: 1.9)",
    )
    c.add_argument(
        "--merged-prs-month",
        type=float,
        default=None,
        help="also project R2 traffic and read charges at this monthly merge rate",
    )
    c.add_argument(
        "--ai-usd-per-changed-loc",
        type=float,
        default=None,
        help="override measured preparation + review + revision API-equivalent cost",
    )
    c.add_argument(
        "--ai-family",
        choices=["observed", "sol", "opus"],
        default="observed",
        help="measured AI scenario used in the LOC headline (default: observed mix)",
    )
    c.add_argument(
        "--changed-loc-per-pr",
        type=float,
        default=275.42,
        help="mean additions plus deletions per authored PR (measured default: 275.42)",
    )
    c.add_argument(
        "--changed-per-net-loc",
        type=float,
        default=275.42 / 257.60,
        help="changed-to-net-retained LOC churn multiplier (measured default: 1.069)",
    )
    c.add_argument(
        "--reference-repo-loc",
        type=float,
        default=None,
        help="CI/R2 baseline size in LOC (default: --current-repo-loc)",
    )
    c.add_argument(
        "--current-repo-loc",
        type=float,
        default=2.7e6,
        help="repository size at which to evaluate the headline marginal cost (2026-10-12 snapshot: 2.7e6)",
    )
    c.add_argument(
        "--projection-loc",
        type=float,
        action="append",
        default=None,
        help="target repository LOC for an integrated projection (repeatable; defaults: 1e6, 1e7, 1e8)",
    )

    # cli_flags.py defines the doctor flags: the package reads them for `doctor --host` before it
    # loads the project configuration.
    add_doctor_flags(sub.add_parser("doctor", help="check the environment (tools, bubble, quota creds)"))

    add_workers_parser(sub)
    add_budget_parser(sub)
    from .credits_cli import add_parser as add_credits_parser

    add_credits_parser(sub)
    from .audits_cli import add_parser as add_audits_parser

    add_audits_parser(sub)
    sub.add_parser("_fleet-protocol", help=argparse.SUPPRESS)
    target_info = sub.add_parser("_targets-inspect", help=argparse.SUPPRESS)
    target_info.add_argument("--file", type=Path, required=True)

    # Hidden internal subcommands.
    r = sub.add_parser("_round", add_help=False)
    add_work_flags(r)
    hb = sub.add_parser("_heartbeat", add_help=False)
    hb.add_argument("key")
    hb.add_argument("--ppipe", type=int, default=None)
    ep = sub.add_parser("_egress-probe", add_help=False)
    ep.add_argument("--worker-id", dest="worker_id", default=None)
    add_github_account_flag(ep)
    rb = sub.add_parser("_relink-between-rounds", add_help=False)
    rb.add_argument("--state-dir", required=True)
    mr = sub.add_parser("_managed-run", add_help=False)
    mr.add_argument("--spec", required=True)
    mr.add_argument("--state-dir", required=True)
    mr.add_argument("--runtime-dir", required=True)
    mr.add_argument("--config", default=None)
    return p


def resolve_pace(cmd: str | None, args) -> None:
    """Settle the pacing curve for this process: validate the spec that will actually be used, and
    install a --pace override into $TAUCETI_PACE so the pacer (which reads it live) and any loop child
    see it.

    A malformed curve must fail loudly, not silently degrade to the default, which is not what the
    operator asked for. $TAUCETI_PACE is checked for EVERY subcommand as a configuration lint: most do
    not pace, but a stale export is a mistake worth naming wherever it is noticed, and a child spawned
    from here would inherit it.

    `work`/`_round` are the commands that REPLACE it. Where one carries --pace, that flag is the spec
    this run uses and the environment is overwritten below, so validating the environment as well would
    let a stale export veto the flag documented to override it. `workers add --pace` is not this: it
    records a curve for a worker launched later, leaves this environment alone, and is validated as
    configuration (see WorkerSpec.from_dict).

    The per-provider curves ($TAUCETI_PACE_CLAUDE / --pace-claude, and the same for codex) are settled
    the same way, each flag against its own variable.

    Validation and installation live together, one step before dispatch, so no code can run against a
    curve that has been checked but not applied — or applied but not checked."""
    overrides = {}
    for dest, var in (("pace", "TAUCETI_PACE"), *((f"pace_{p}", pace_env(p)) for p in PACE_PROVIDERS)):
        override = getattr(args, dest, None) if cmd in ("work", "_round") else None
        flag = "--" + dest.replace("_", "-")
        spec, source = (override, flag) if override is not None else (os.environ.get(var), f"${var}")
        if spec is not None:
            try:
                parse_pace_curve(spec)
            except ValueError as e:
                raise Die(f"{source}: {e}") from None
        if override is not None:
            overrides[var] = override
    os.environ.update(overrides)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    from tauceti_tools.project import conf_argument

    selected_conf, remaining = conf_argument(list(sys.argv[1:] if argv is None else argv))
    args = parser.parse_args(remaining)
    cmd = args.cmd
    from . import HOST_DOCTOR

    if HOST_DOCTOR and not (cmd == "doctor" and args.host):
        # The package skipped the project bootstrap for `doctor --host` (cli_flags.py); nothing else
        # may run without it.
        raise Die("the project configuration was not loaded for this command; this is a bug in cli_flags.py")
    if cmd in ("work", "_round"):
        agent = resolve_agent(args)
        only = resolve_tasks(args.only, args.skip)
        args.pi_profile = _pi_work_profile(args, agent, only)
    if cmd == "_relink-between-rounds":
        from .background_relink import main as relink_between_rounds

        return relink_between_rounds(args.state_dir)
    if cmd == "_targets-inspect":
        from .targets import describe_targets, load_targets

        print(json.dumps(describe_targets(load_targets(args.file)), ensure_ascii=False))
        return 0
    if cmd in (None, "work", "_round", "status"):
        from .worker_sources import configure

        configure(args)
    if cmd == "verify":
        from .verification import command

        return command(args)
    if cmd == "activity":
        from .activity import command

        return command(args)
    if cmd == "cleanup":
        from .retention import cmd_cleanup

        return cmd_cleanup(args)
    if cmd == "purge":
        from .purge import cmd_purge

        return cmd_purge(args)
    if cmd == "credits":
        from .credits_cli import command as credits_command

        return credits_command(args)
    if cmd == "audits":
        from .audits_cli import command as audits_command

        return audits_command(args)

    from .config import max_open_prs
    from .overlaps import batch_size
    from .quota import codex_auto_refresh, codex_refresh_plans

    for field, variable in (
        ("overlap_batch_commits", "TAUCETI_OVERLAP_BATCH_COMMITS"),
        ("max_open_prs", "TAUCETI_MAX_OPEN_PRS"),
    ):
        if getattr(args, field, None) is not None:
            os.environ[variable] = str(getattr(args, field))
    try:
        batch_size()
        max_open_prs()
        codex_auto_refresh(os.environ.get("TAUCETI_CODEX_AUTO_REFRESH"))
        codex_refresh_plans(os.environ.get("TAUCETI_CODEX_REFRESH_PLANS"))
    except ValueError as error:
        raise Die(str(error)) from None

    resolve_pace(cmd, args)
    for field, variable in (
        ("github_state_url", "TAUCETI_GITHUB_STATE_URL"),
        ("github_state_token_file", "TAUCETI_GITHUB_STATE_TOKEN_FILE"),
    ):
        # `workers add` declares these with a None default (the worker definition's "unset"),
        # unlike the SUPPRESSed process-wide flags: only an explicit value configures this process.
        if (value := getattr(args, field, None)) is not None:
            os.environ[variable] = str(Path(value).expanduser().resolve()) if field.endswith("file") else value
    from .config import max_open_prs

    if getattr(args, "max_open_prs", None) is not None:
        os.environ["TAUCETI_MAX_OPEN_PRS"] = str(args.max_open_prs)
    try:
        max_open_prs()
    except ValueError as error:
        raise Die(f"TAUCETI_MAX_OPEN_PRS {error}") from None

    if cmd == "_fleet-protocol":
        print(
            json.dumps(
                {
                    "version": 1,
                    "admission": True,
                    "events": True,
                    "activity": 1,
                    "roadmap_focus": 1,
                    "roadmap_targets": 1,
                    "roadmap_targets_fallback": 1,
                    "goal": 1,
                    "targets_inspect": 1,
                    "targets_format": 2,
                    "self_tested": 1,
                    "source_selection": 1,
                    "prefer_forge": 1,
                    "review_first": 1,
                    "graceful_restart": 1,
                }
            )
        )
        return 0
    if cmd == "budget":
        try:
            return cmd_budget(args)
        except (BudgetError, OSError) as error:
            raise Die(str(error)) from None
    if cmd in (None, "status", "doctor", "work", "_round", "_egress-probe", "overlap"):
        from .github_transport import install_proxy

        if getattr(args, "worker_id", None):
            os.environ["TAUCETI_WORKER_ID"] = sanitize_wid(args.worker_id)
        if getattr(args, "clear_halt", False):
            if halt_file() is None:
                raise Die("--clear-halt needs --worker-id (or $TAUCETI_WORKER_ID)")
            return clear_halt(halt_file())
        install_proxy()
        if cmd in ("work", "_round"):
            report_runtime(max_open_prs=max_open_prs())
        if cmd == "work" and getattr(args, "loop", False):
            report_runtime(github_transport_loop_rev=os.environ.get("TAUCETI_GITHUB_TRANSPORT_REV"))
        from .worker_sources import forgejo_identity, verify_forgejo_identity

        account = getattr(args, "github_account", os.environ.get("TAUCETI_GITHUB_ACCOUNT"))
        halts = cmd in ("work", "_round")
        looping = cmd == "work" and getattr(args, "loop", False)
        if halts and (account is not None or forgejo_identity()):
            refuse_if_halted(halt_file())
        try:
            if account is not None:
                args.github_account = pin_github_account(account, wait_for_reset=looping, recheck=halts)
            if halts:
                verify_forgejo_identity()
        except (Halted, AuthenticationWait) as refusal:
            if not halts:
                raise Die(str(refusal)) from None
            if isinstance(refusal, Halted):
                write_halt(halt_file(), refusal)
                raise
            if not looping:
                raise
            # A loop waits for the credential to be fixed instead of exiting into a restart.
            login = await_credentials(account, refusal)
            if account is not None:
                args.github_account = login
        if account is not None:
            report_runtime(github_account=args.github_account)

    if cmd == "overlap":
        from .overlaps import initialize

        return initialize(Config.resolve(args.worker_id), args.mathlib_commit)
    if cmd is None:
        return cmd_tui(args)
    if cmd == "status":
        return cmd_status(args)
    if cmd == "usage":
        return cmd_usage(args)
    if cmd == "cost-model":
        return cmd_cost_model(args)
    if cmd in ("work", "_round"):
        prs = resolve_pr_targets(getattr(args, "pr", []))
        raise_on_untargetable_tasks(prs, only)
        # --account names a CODEX account, so the round must be committed to Codex before it starts.
        # Under `auto` the pacer may legitimately land on Claude, and there is no honest answer then:
        # silently ignoring the flag would spend on an account the operator did not authorise, and
        # failing at that point would look like TauCeti reneging on `auto`. Refuse up front instead.
        if getattr(args, "account", None) and agent != "codex":
            raise Die(
                f"--account is a Codex account check, so it needs an explicit --agent codex; got "
                f"--agent {agent}. "
                + (
                    "`auto` may pick Claude, which has no account to check against."
                    if agent == "auto"
                    else "TauCeti cannot check a Claude account: unlike Codex, Claude Code keeps no "
                    "account identity in the credential this worker mirrors."
                )
            )
        return cmd_work(args, only=only, prs=prs, agent=agent, one_round=(cmd == "_round"))
    if cmd == "doctor":
        return cmd_doctor(args)
    if cmd == "workers":
        return cmd_workers(args)
    if cmd == "_heartbeat":
        return cmd_heartbeat(args)
    if cmd == "_egress-probe":
        return cmd_egress_probe(args)
    if cmd == "_managed-run":
        return cmd_managed_runner(args)
    parser.print_help()
    return 64


def cmd_cost_model(args) -> int:
    numeric = {
        "--ci-builds-per-pr": args.ci_builds_per_pr,
        "--ci-minutes-per-build": args.ci_minutes_per_build,
        "--main-ci-minutes": args.main_ci_minutes,
        "--pr-runner-usd-minute": args.pr_runner_usd_minute,
        "--main-runner-usd-minute": args.main_runner_usd_minute,
        "--cache-gib": args.cache_gib,
        "--retained-cache-gib": args.retained_cache_gib,
        "--ci-fixed-weight": args.ci_fixed_weight,
        "--ci-touched-weight": args.ci_touched_weight,
        "--ci-repo-weight": args.ci_repo_weight,
        "--main-fixed-weight": args.main_fixed_weight,
        "--main-touched-weight": args.main_touched_weight,
        "--main-repo-weight": args.main_repo_weight,
    }
    if args.ai_usd_per_changed_loc is not None:
        numeric["--ai-usd-per-changed-loc"] = args.ai_usd_per_changed_loc
    if args.merged_prs_month is not None:
        numeric["--merged-prs-month"] = args.merged_prs_month
    for flag, value in numeric.items():
        if not math.isfinite(value) or value < 0:
            raise Die(f"{flag} must be a non-negative finite number")
    if args.limit < 0:
        raise Die("--limit must be a non-negative integer")
    if args.cache_objects < 0:
        raise Die("--cache-objects must be a non-negative integer")
    reference_repo_loc = args.current_repo_loc if args.reference_repo_loc is None else args.reference_repo_loc
    positive = {
        "--changed-loc-per-pr": args.changed_loc_per_pr,
        "--changed-per-net-loc": args.changed_per_net_loc,
        "--reference-repo-loc": reference_repo_loc,
        "--current-repo-loc": args.current_repo_loc,
    }
    projections = args.projection_loc or [1e6, 1e7, 1e8]
    for i, value in enumerate(projections):
        positive[f"--projection-loc #{i + 1}"] = value
    for flag, value in positive.items():
        if not math.isfinite(value) or value <= 0:
            raise Die(f"{flag} must be a positive finite number")
    pr_weights = (args.ci_fixed_weight, args.ci_touched_weight, args.ci_repo_weight)
    main_weights = (args.main_fixed_weight, args.main_touched_weight, args.main_repo_weight)
    if sum(pr_weights) <= 0:
        raise Die("the three --ci-*-weight decomposition values may not all be zero")
    if sum(main_weights) <= 0:
        raise Die("the three --main-*-weight decomposition values may not all be zero")
    pr_shares = tuple(value / sum(pr_weights) for value in pr_weights)
    main_shares = tuple(value / sum(main_weights) for value in main_weights)
    report = analyze_costs(args.logs_dir, args.state_dir, args.limit)
    report["ai_reviews"] = analyze_review_archive(args.review_data_dir or archive_root(), args.state_dir)
    report["ai_cost_model"] = measured_ai_model(report, report["ai_reviews"], args.changed_loc_per_pr)
    report["infrastructure"] = infrastructure_model(
        pr_builds=args.ci_builds_per_pr,
        pr_runner_minutes=args.ci_minutes_per_build,
        pr_runner_vcpus=8,
        main_runner_minutes=args.main_ci_minutes,
        main_runner_vcpus=2,
        pr_runner_usd_minute=args.pr_runner_usd_minute,
        main_runner_usd_minute=args.main_runner_usd_minute,
        cache_objects=args.cache_objects,
        cache_gib=args.cache_gib,
        retained_cache_gib=args.retained_cache_gib,
        merged_prs_month=args.merged_prs_month,
        pr_component_shares=pr_shares,
        main_component_shares=main_shares,
    )
    report["current_ci"] = current_ci_model(
        report["infrastructure"], reference_repo_loc=reference_repo_loc, current_repo_loc=args.current_repo_loc
    )
    measured_ai = report["ai_cost_model"]["scenarios"][args.ai_family]["usd_per_changed_loc"]
    selected_ai = args.ai_usd_per_changed_loc if args.ai_usd_per_changed_loc is not None else measured_ai
    report["ai_cost_model"]["selected"] = {
        "family": "override" if args.ai_usd_per_changed_loc is not None else args.ai_family,
        "usd_per_changed_loc": selected_ai,
    }
    if selected_ai is not None:
        report["loc_cost"] = loc_cost_model(
            report["infrastructure"],
            ai_usd_per_changed_loc=selected_ai,
            changed_loc_per_pr=args.changed_loc_per_pr,
            changed_per_net_loc=args.changed_per_net_loc,
            reference_repo_loc=reference_repo_loc,
            current_repo_loc=args.current_repo_loc,
            projection_locs=projections,
        )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_cost_report(report))
    return 0


def _usage_burn_rate(value: str | float | None, label: str) -> float | None:
    if value is None or value == "":
        return None
    try:
        rate = float(value)
    except (TypeError, ValueError):
        raise Die(f"{label} must be a non-negative finite number") from None
    if not math.isfinite(rate) or rate < 0:
        raise Die(f"{label} must be a non-negative finite number")
    return rate


def _fmt_usage_number(value) -> str:
    return "?" if value is None else f"{value:g}"


def cmd_usage(args) -> int:
    providers = getattr(args, "provider", None) or ["kiro", "openrouter"]
    timeout = getattr(args, "timeout", 30.0)
    if not math.isfinite(timeout) or timeout <= 0:
        raise Die("--timeout must be a positive finite number")
    snap = usage_snapshot(
        providers=providers,
        kiro_burn_rate=_usage_burn_rate(args.kiro_burn_rate, "--kiro-burn-rate"),
        openrouter_burn_rate=_usage_burn_rate(args.openrouter_burn_rate, "--openrouter-burn-rate"),
        timeout=timeout,
    )
    if getattr(args, "json", False):
        print(json.dumps(snap, indent=2, sort_keys=True))
        return 0 if all(v.get("ok") for v in snap.values()) else 1

    for provider in providers:
        value = snap[provider]
        if not value.get("ok"):
            print(f"{provider}: unavailable ({value.get('error')})")
            continue
        if provider == "kiro":
            print(
                f"kiro: {value.get('plan_name') or 'unknown plan'}"
                + (f"; resets {value['billing_cycle_reset']}" if value.get("billing_cycle_reset") else "")
            )
            for item in value.get("usage_breakdowns", []):
                line = (
                    f"  {item.get('displayName') or item.get('resourceType') or 'credits'}: "
                    f"{_fmt_usage_number(item.get('used'))}/{_fmt_usage_number(item.get('limit'))} "
                    f"{item.get('unit')} ({_fmt_usage_number(item.get('percentage'))}% used, "
                    f"{_fmt_usage_number(item.get('remaining'))} left)"
                )
                if item.get("estimated_rounds_remaining") is not None:
                    line += f"; ~{item['estimated_rounds_remaining']:.1f} rounds at configured burn"
                print(line)
        else:
            print("openrouter:")
            key = value.get("key")
            if key:
                line = f"  key {key.get('label') or '(unnamed)'}: {_fmt_usage_number(key.get('used'))} USD used" + (
                    f", {_fmt_usage_number(key.get('remaining'))} of "
                    f"{_fmt_usage_number(key.get('limit'))} USD key limit left"
                    if key.get("limit") is not None
                    else "; no key spending limit"
                )
                if key.get("estimated_rounds_remaining") is not None:
                    line += f"; ~{key['estimated_rounds_remaining']:.1f} rounds at configured burn"
                print(line)
            account = value.get("account")
            if account:
                line = (
                    f"  account credits: {_fmt_usage_number(account.get('used'))}/"
                    f"{_fmt_usage_number(account.get('purchased'))} USD used, "
                    f"{_fmt_usage_number(account.get('remaining'))} left"
                )
                if account.get("estimated_rounds_remaining") is not None:
                    line += f"; ~{account['estimated_rounds_remaining']:.1f} rounds at configured burn"
                print(line)
            elif value.get("account_unavailable_reason"):
                print(f"  account credits: not queried ({value['account_unavailable_reason']})")
    return 0 if all(v.get("ok") for v in snap.values()) else 1


def survey_json(sv, sources=None) -> dict:
    """A survey for `status --json`, saying whether its account open-PR count and its open-PR
    totals are complete, and how old a fallback listing behind it is. With `sources`, the
    surveys of every selected forge, completeness covers all of them (the top-level survey);
    without, it is this survey's own forge's (each `sources` entry)."""
    surveys = [value for _, _, value in sources] if sources else [sv]
    return {
        **dataclasses.asdict(sv),
        "open_count_complete": all(getattr(value, "open_count_complete", True) for value in surveys),
        "open_totals_complete": all(
            not value.github_failed and getattr(value, "open_totals_complete", True) for value in surveys
        ),
        "inventory_fallback_age": getattr(sv, "_inventory_fallback_age", None),
    }


def cmd_status(args) -> int:
    cfg = Config.resolve(getattr(args, "worker_id", None))
    gh = GitHub()
    rs = ReviewState(cfg, gh)
    counters = Counters(cfg)
    from .worker_sources import enabled

    sources = None
    if enabled():
        from .multi_source import collect

        worker = Worker(cfg, gh, rs, counters, None, None)
        options = RoundOpts(only=[], agent="auto", work_model="auto", sandbox_host=True, dry_run=True)
        sources = collect(worker, options, display=True)
        sv = next((item[2] for item in sources if item[0] == "github"), sources[0][2])
    else:
        from .umbrellas import display_umbrella

        sv = survey(cfg, gh, rs, counters, deep=True, umbrella=display_umbrella(gh))
    _, quota_snap = Quota(cfg).choose(None)
    if _have("agy"):
        try:
            quota_snap["agy"] = Quota(cfg).agy()
        except Exception as e:
            quota_snap["agy"] = Provider("agy", False, None, error=str(e))

    if getattr(args, "json", False):
        out = {
            "survey": survey_json(sv, sources),
            "quota": {k: dataclasses.asdict(v) for k, v in quota_snap.items()},
            "pace_curves": effective_pace_specs(),
        }
        if sources is not None:
            out["sources"] = {name: survey_json(value) for name, _, value in sources}
        print(json.dumps(out, indent=2, default=str))
        return int(all(value.github_failed for _, _, value in sources)) if sources else int(sv.github_failed)

    from rich.console import Console

    if sources is not None:
        console = Console()
        for name, _, value in sources:
            console.print(name, style="bold")
            render_survey(value, console, quota_snap)
        return int(all(value.github_failed for _, _, value in sources))
    render_survey(sv, Console(), quota_snap)
    return 1 if sv.github_failed else 0


def check_roadmap_scope(gh=None) -> None:
    """Die when the roadmap scope names no roadmap area or umbrella; warn about --roadmap-skip
    entries that name no area. Only a concrete name costs a read of the roadmap repository."""
    from .config import roadmap_skip
    from .umbrellas import unknown_roadmap, unknown_skips

    name, skip = roadmap_only(), roadmap_skip()
    if (name is None or name in ("", "any", "auto")) and not skip:
        return
    gh = gh or GitHub()
    if problem := unknown_roadmap(gh, name):
        raise Die(problem)
    if warning := unknown_skips(gh, skip):
        warn_red(warning)


def apply_all_roadmaps(args) -> None:
    """--all-roadmaps / --no-all-roadmaps override $TAUCETI_ALL_ROADMAPS for this run and its loop
    children (read live via all_roadmaps()); neither leaves the inherited value."""
    if getattr(args, "all_roadmaps", None) is not None:
        os.environ["TAUCETI_ALL_ROADMAPS"] = "1" if args.all_roadmaps else "0"


def apply_full_quality(args) -> None:
    """--full-quality / --not-full-quality override $TAUCETI_FULL_QUALITY for this run and its loop
    children (read live via full_quality()); neither leaves the inherited value, unset meaning full."""
    if getattr(args, "full_quality", None) is not None:
        os.environ["TAUCETI_FULL_QUALITY"] = "1" if args.full_quality else "0"


def cmd_work(args, *, only: list[str], agent: str, one_round: bool, prs: tuple[int, ...] = ()) -> int:
    pi_profile = getattr(args, "pi_profile", None) or _pi_work_profile(args, agent, only)
    if "security-audit" in only:
        from .security_audit import require_admin

        problem = security_audit_problem(
            only,
            agent=agent,
            prs=prs,
            author_override=bool(getattr(args, "author_model", None) or getattr(args, "author_effort", None)),
            api=getattr(args, "claude_billing", None) == "api" or api_mode(),
        )
        if problem:
            raise Die(problem)
        require_admin()  # Before quota/model selection, including on the loop-driver path.
    # Before the outbox drain: replaying retained publications honours the switch.
    if getattr(args, "reactions", None) is False:
        os.environ["TAUCETI_REACTIONS"] = "0"
    if one_round and not getattr(args, "dry_run", False):
        from . import review_app
        from .github_outbox import drain

        pending = drain()
        # The review App's retained writes live in its own outbox and replay under its own token.
        pending += review_app.drain()
        if pending:
            log(f"GitHub publications awaiting retry or reconciliation: {len(pending)}; retaining completed work")
            reason = f"{len(pending)} retained GitHub publications awaiting retry or reconciliation"
            report_runtime(publication_pending_count=len(pending))
            log(reason + "; selecting unrelated work while recovery continues")
        else:
            report_runtime(publication_pending_count=0)
    try:
        configure_api(args, agent)
    except (BudgetError, OSError) as error:
        raise Die(str(error)) from None
    # --host used to opt OUT of the bubble sandbox; running on the host is now the default, so the flag
    # is a no-op we only warn about. --bubble is the way to opt back INTO the sandbox.
    if getattr(args, "host", False):
        warn_red(
            "--host is now the default (the agent runs directly on the host); it is a no-op. "
            "Pass --bubble to run inside the sandbox instead"
        )
    normalize_claude_usage_credentials()
    # The pacer reads this to know which Claude credential the agents receive; loop children re-pin it.
    os.environ["TAUCETI_CLAUDE_AGENT_CREDENTIAL"] = claude_agent_credential_route(
        only, bubble=getattr(args, "bubble", False)
    )
    author_model = getattr(args, "author_model", None)
    author_effort = getattr(args, "author_effort", None)
    resolved_author_fallback_model = getattr(args, "resolved_author_fallback_model", None)
    if (author_model is not None or author_effort is not None) and agent == "auto":
        raise Die("--author-model/--author-effort require an explicit --agent; auto may choose another provider")
    if author_model and agent == "agy":
        # The pacer picks the agy quota group from this; loop children inherit it.
        os.environ["TAUCETI_AUTHORING_AGY_MODEL"] = author_model.strip()
    if author_effort and agent in OPENROUTER_MODELS:
        raise Die(f"--author-effort is not supported for the OpenRouter provider {agent!r}")
    # --roadmap-only overrides the env for this run (and is inherited by loop children, which read it
    # live via roadmap_only()). Empty string is a meaningful value: "all areas".
    if getattr(args, "roadmap_only", None) is not None:
        os.environ["TAUCETI_ROADMAP_ONLY"] = args.roadmap_only
    source = resolve_source(args, only)
    if source is not None:
        args.source = source
    # --roadmap-skip likewise overrides the env and is inherited by loop children (read live via
    # roadmap_skip()).
    if getattr(args, "roadmap_skip", None) is not None:
        os.environ["TAUCETI_ROADMAP_SKIP"] = args.roadmap_skip
    apply_all_roadmaps(args)
    # Refuse a --roadmap-only (or $TAUCETI_ROADMAP_ONLY) that names no roadmap area or umbrella before
    # anything starts: a misspelling let authoring run past --max-open-prs (issue 1164). The driver
    # checks; its rounds check again in round_scope, since the dashboard can change the value live.
    # Explicit --pr targets replace the roadmap scope (round_scope), so they skip the check.
    if not one_round and not prs:
        check_roadmap_scope()
    # --roadmap-targets likewise. The path is made absolute for loop children, and the driver parses
    # the file once so that a missing or unmarked list stops the worker at startup.
    if getattr(args, "roadmap_targets", None) is not None:
        chosen = args.roadmap_targets.strip()
        os.environ["TAUCETI_ROADMAP_TARGETS"] = str(Path(chosen).expanduser().resolve()) if chosen else ""
    if not one_round and roadmap_targets() is not None:
        from .targets import load_targets

        load_targets(roadmap_targets())
    for flag, variable in (
        ("progress_strategy", "TAUCETI_PROGRESS_STRATEGY"),
        ("progress_max_open", "TAUCETI_PROGRESS_MAX_OPEN"),
        ("progress_skip", "TAUCETI_PROGRESS_SKIP"),
    ):
        if getattr(args, flag, None) is not None:
            os.environ[variable] = str(getattr(args, flag))
    try:
        if progress_strategy() is not None:
            validate_progress_strategy(progress_strategy())
    except ValueError as e:
        raise Die(f"--progress-strategy / $TAUCETI_PROGRESS_STRATEGY {e}") from None
    try:
        progress_max_open()
    except ValueError as e:
        raise Die(f"--progress-max-open / $TAUCETI_PROGRESS_MAX_OPEN {e}") from None
    if getattr(args, "roadmap_targets_fallback", None) is not None:
        os.environ["TAUCETI_ROADMAP_TARGETS_FALLBACK"] = "1" if args.roadmap_targets_fallback else "0"
    if getattr(args, "goal", None) is not None:
        os.environ["TAUCETI_GOAL"] = args.goal.strip()
    if getattr(args, "goal_only", None) is not None:
        os.environ["TAUCETI_GOAL_ONLY"] = "1" if args.goal_only else "0"
    if goal() is not None:
        from .targets import check_goal_name

        check_goal_name(goal())  # the file is read by each round, from that round's roadmap checkout
        if roadmap_targets() is not None:
            raise Die("--goal and --roadmap-targets are exclusive: a goal is a target list")
    # Persist the operator's choice into loop children and recovery rounds.
    if getattr(args, "self_tested", None) is not None:
        os.environ["TAUCETI_SELF_TESTED"] = "1" if args.self_tested else "0"
    apply_full_quality(args)
    if getattr(args, "audits", None) is not None:
        os.environ["TAUCETI_AUDITS"] = "1" if args.audits else "0"
    if getattr(args, "audits_per_day", None) is not None:
        os.environ["TAUCETI_AUDITS_PER_DAY"] = str(args.audits_per_day)
    audits_per_day()
    # --extra-roadmap-prompt likewise: validated here, at the boundary, then read live by do_roadmap via
    # extra_roadmap_prompt() so loop children see it without a flag of their own.
    if getattr(args, "extra_roadmap_prompt", None) is not None:
        try:
            os.environ["TAUCETI_EXTRA_ROADMAP_PROMPT"] = validate_extra_roadmap_prompt(args.extra_roadmap_prompt)
        except ValueError as e:
            raise Die(f"--extra-roadmap-prompt: {e}") from None
    elif os.environ.get("TAUCETI_EXTRA_ROADMAP_PROMPT") is not None:
        try:
            validate_extra_roadmap_prompt(os.environ["TAUCETI_EXTRA_ROADMAP_PROMPT"])
        except ValueError as e:
            raise Die(f"$TAUCETI_EXTRA_ROADMAP_PROMPT: {e}") from None
    # Guidance for a worker that never authors from the roadmap goes nowhere. Warn rather than refuse
    # (unlike --source): a fleet-wide extra_roadmap_prompt should survive a worker's phases changing.
    # Only the driver warns; its _round children carry the same env and would repeat it every round.
    if not one_round and extra_roadmap_prompt() is not None and only and "roadmap" not in only:
        warn_red(
            "--extra-roadmap-prompt is set but the roadmap phase is not among --only "
            f"({', '.join(only)}); no round will use it"
        )
    # --roadmap-extra-identities and --ignore-claims override the env and are inherited by loop
    # children (read live via roadmap_extra_identities() / respect_claims()).
    if getattr(args, "roadmap_extra_identities", None) is not None:
        os.environ["TAUCETI_ROADMAP_EXTRA_IDENTITIES"] = args.roadmap_extra_identities
    if getattr(args, "respect_claims", None) is False:
        os.environ["TAUCETI_RESPECT_CLAIMS"] = "false"
    if getattr(args, "own_branches", None) is not None:
        os.environ["TAUCETI_OWN_BRANCHES"] = args.own_branches
    try:
        own_branches()
    except re.error as e:
        raise Die(f"--own-branches / $TAUCETI_OWN_BRANCHES: not a regular expression ({e})") from None
    # --auto-refresh likewise, so a loop child renews on the same authority the driver was given.
    if getattr(args, "auto_refresh", None):
        os.environ["TAUCETI_AUTO_REFRESH"] = "1"
    # --pace is settled in resolve_pace, before dispatch, together with the environment it overrides.
    # --stream restores live agent output (default redirects it to a log file). Set in the env so loop
    # children inherit it.
    if getattr(args, "stream", False):
        os.environ["TAUCETI_STREAM"] = "1"
    # The undocumented review throttles. Resolve them here — before the loop branch below, which never
    # builds a RoundOpts of its own — and pin the effective values in the env, which is how each
    # `_round` child (and a managed worker's process tree) inherits them.
    review_min_queue = resolve_review_throttle(
        getattr(args, "review_min_queue", None), "TAUCETI_REVIEW_MIN_QUEUE", "--review-min-queue"
    )
    review_min_age = resolve_review_throttle(
        getattr(args, "review_min_age", None), "TAUCETI_REVIEW_MIN_AGE", "--review-min-age"
    )
    os.environ["TAUCETI_REVIEW_MIN_QUEUE"] = str(review_min_queue)
    os.environ["TAUCETI_REVIEW_MIN_AGE"] = str(review_min_age)
    # Resolve the worker id. An explicit --worker-id (or $TAUCETI_WORKER_ID, which loop children inherit)
    # pins it; with neither, auto-assign the lowest free slot (worker1, worker2, ...) so several
    # `work --loop` terminals on one host don't collide without the operator hand-numbering them. Pinning
    # the chosen id in the env makes Config.resolve and loop children agree on it.
    explicit = getattr(args, "worker_id", None) or os.environ.get("TAUCETI_WORKER_ID")
    is_loop_driver = getattr(args, "loop", False) and not one_round
    # The managed wrapper holds the write end of this inherited pipe. EOF means that wrapper was
    # hard-killed before it could forward SIGTERM; stop this loop so it cannot become an orphan.
    parent_pipe = os.environ.pop("TAUCETI_PARENT_PIPE_FD", None)
    if parent_pipe is not None and is_loop_driver:
        fd = int(parent_pipe)

        def stop_with_parent() -> None:
            try:
                while os.read(fd, 1):
                    pass
            except OSError:
                pass
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass
            os.kill(os.getpid(), signal.SIGTERM)

        threading.Thread(target=stop_with_parent, name="tauceti-parent-watch", daemon=True).start()
    if legacy_project():
        from .paths import refuse_virtualenv_data_root

        refuse_virtualenv_data_root(warn=is_loop_driver)  # rounds of a loop: warned once already
    if explicit:
        wid = sanitize_wid(explicit)
        # A top-level loop driver also reserves its slot, so an auto-assigned peer in another terminal
        # can't pick the same id (e.g. you restart `--worker-id worker2` while others auto-assign). The
        # _round children (which inherit this id) and one-shot rounds skip this; they arbitrate via the
        # per-round round.lock instead, so reserving here would only make a child collide with its parent.
        if is_loop_driver and not acquire_slot(wid):
            if os.environ.get("TAUCETI_MANAGED") == "1":
                raise Die(f"worker slot '{wid}' is already held by another loop; the manager will retry after it exits")
            warn_red(
                f"another loop already holds worker slot '{wid}'; they will contend on its state, "
                f"$HOME, and quota pacing — use a distinct --worker-id"
            )
    else:
        wid = auto_assign_wid()
        os.environ["TAUCETI_WORKER_ID"] = wid
        log(f"auto-assigned worker slot {wid} (override with --worker-id)")
        from .worker_sources import forgejo_identity

        if getattr(args, "github_account", None) or forgejo_identity():
            refuse_if_halted(halt_file())
    # A distinct worker id implies its own credential directories (so several workers' refreshes don't
    # race); --isolate-home forces it even for the 'default' id. This must run BEFORE Config.resolve so
    # cfg.home and the credential paths derived from it point at the per-worker copy. Off macOS that
    # means moving $HOME; on macOS $HOME deliberately stays put and $CLAUDE_CONFIG_DIR/$CODEX_HOME carry
    # the isolation instead (see isolate_home). Either way it is a no-op once already isolated, so loop
    # children that inherit the environment don't re-isolate.
    from .activity import pin_root

    pin_root()
    if problem := claude_usage_configuration_problem(Config.resolve(wid), check_identity=False):
        raise Die(problem)
    if pi_profile:
        args.pi_profile = pi_profile
        pin_pi_installation()
    if wid != "default" or getattr(args, "isolate_home", False):
        isolate_home(wid)
    cfg = Config.resolve(wid)
    if problem := claude_usage_configuration_problem(cfg, check_identity=False):
        raise Die(problem)
    # Tee this process's log() output to a per-worker file so a `work --loop` started in a bare terminal
    # still leaves an on-disk record to monitor. The loop driver picks one session file and exports its
    # path; the _round children it spawns inherit TAUCETI_LOG_FILE and append to the SAME file.
    set_log_file(cfg.logdir)
    if getattr(args, "loop", False) and not one_round:
        # The loop driver never builds a RoundOpts, so the round-level check below is not on this path;
        # its children get theirs. Check here too, so a wrong --account costs one command rather than a
        # full survey, and so the operator sees the message before the loop's own output buries it.
        raise_on_account_mismatch(cfg, getattr(args, "account", None), agent, "account")
        return cmd_loop(args, cfg, only=only, agent=agent, prs=prs)
    dry = getattr(args, "dry_run", False)
    ignore_quota = getattr(args, "ignore_quota", False)
    quota_cmd = getattr(args, "quota_cmd", None)

    with RoundContext(cfg, record_activity=not dry) as ctx:  # one round per worker; cleanup + signals
        # Lifecycle test hooks (no GitHub, no model, no mutation) — exercise lock / fd-leak / timeout.
        hb = os.environ.get("TAUCETI_TEST_HEARTBEAT")
        if hb:
            Claims(cfg, ctx).start_heartbeat("branch/test", os.environ.get("CLAIM_REPO") or TAUCETI)
            log(f"[test] heartbeat started; holding {hb}s then exiting")
            time.sleep(int(hb))
            return 0
        hold = os.environ.get("TAUCETI_TEST_HOLD")
        if hold:
            subprocess.Popen(["sleep", hold])  # grandchild; close_fds=True ⇒ must NOT inherit the lock fd
            log(f"[test] spawned 'sleep {hold}' grandchild, round exiting immediately")
            return 0
        slp = os.environ.get("TAUCETI_TEST_SLEEP")
        if slp:
            log(f"[test] holding the lock and sleeping {slp}s")
            time.sleep(int(slp))
            return 0

        # Rendered review output awaiting publication is posted before provider admission: it only
        # retries GitHub (or native forge) API writes of a review that already finished.
        if not dry and set(only) != {"security-audit"}:
            try:
                if os.environ.get("TAUCETI_WORKER_FORGES") != "forgejo":
                    try:
                        review_gh = GitHub()
                        from types import SimpleNamespace

                        from .review_runtime import recover as recover_review

                        if recover_review(SimpleNamespace(cfg=cfg, gh=review_gh), numbers=prs):
                            return 0
                    except Exception as error:
                        log(f"review publication retry deferred ({type(error).__name__}); checking other sources")
                from .worker_sources import enabled

                if enabled():
                    from .multi_source import publish_native_reviews

                    if publish_native_reviews(cfg, prs):
                        return 0
            except (Halted, AuthenticationWait):
                raise
            except Exception as error:
                log(f"review publication retry deferred: {type(error).__name__}: {error}")

        # A `_round` child is spawned by a loop driver that forced a usage read moments ago, so it may
        # use that. A one-shot `tauceti work` has nothing recent behind it and must look for itself,
        # rather than refuse the round on a cached verdict that may be an hour old.
        if api_mode():
            work_model = "claude"
        else:
            work_model = resolve_work_model(
                cfg,
                agent,
                dry=dry,
                ignore_quota=ignore_quota,
                quota_cmd=quota_cmd,
                fresh=not one_round,
                **({"already_paced": True} if one_round and getattr(args, "loop_paced", False) else {}),
            )
        authoring_profile = pi_profile
        if authoring_profile is None and work_model != "auto":
            authoring_profile = resolve_authoring_profile(
                work_model,
                cli_model=author_model,
                cli_effort=author_effort,
                resolved_fallback_model=resolved_author_fallback_model,
            )
        gh = GitHub()
        w = Worker(cfg, gh, ReviewState(cfg, gh), Counters(cfg), ctx, Claims(cfg, ctx))
        opts = RoundOpts(
            only=only,
            agent=agent,
            work_model=work_model,
            sandbox_host=not getattr(args, "bubble", False),
            dry_run=dry,
            source=source,
            authoring_profile=authoring_profile,
            account=getattr(args, "account", None),
            review_min_queue=review_min_queue,
            review_min_age=review_min_age,
            prs=prs,
            ignore_quota=ignore_quota,
            quota_cmd=quota_cmd,
            loop_paced=one_round and getattr(args, "loop_paced", False),
        )
        # Before preflight, and NOT gated on --dry-run: --dry-run is how an operator checks their setup,
        # so it is the one run that most needs to answer "am I on the right account?". The check is a
        # file read, so it costs a dry run nothing.
        raise_on_account_mismatch(cfg, opts.account, opts.work_model, "account")
        if not dry:
            preflight(cfg, opts)
        result = run_round(w, opts)  # NoProgress/Die propagate to main()'s handler
        if ctx.activity:
            ctx.activity.rc = result
        return result


def cmd_egress_probe(args) -> int:
    """Open a review-posture bubble (same flags as review_in_bubble) and assert the network boundary:
    the TauCeti-scoped proxy is reachable but arbitrary egress is denied. This is the property that makes
    a tool-using reviewer safe — re-run it whenever the bubble image / security policy changes, and once
    review gains tool use. Prints PROXY_OK + EGRESS_BLOCKED on success; tests/egress.sh asserts both."""
    cfg = Config.resolve(getattr(args, "worker_id", None))
    # set +e so a non-zero curl (the blocked case) doesn't abort the script before we print the verdict.
    probe = (
        "sh -lc 'set +e; "
        "if gh auth token >/dev/null 2>&1 && gh api /repos/TauCetiProject/TauCeti >/dev/null 2>&1; "
        "then echo PROXY_OK; else echo PROXY_FAIL; fi; "
        "if curl -sS --max-time 10 -o /dev/null https://example.com 2>/dev/null; "
        "then echo EGRESS_LEAK; else echo EGRESS_BLOCKED; fi'"
    )
    with RoundContext(cfg) as ctx:
        gh = GitHub()
        w = Worker(cfg, gh, ReviewState(cfg, gh), Counters(cfg), ctx, Claims(cfg, ctx))
        opts = RoundOpts(only=["review"], agent="claude", work_model="claude", sandbox_host=False, dry_run=False)
        # No mounts; cred_model=claude just satisfies bubble's credential flags (the probe runs no model).
        return run_in_bubble(w, TAUCETI, "", opts, inner_cmd=probe, cred_model="claude")


def _have(tool: str) -> bool:
    import shutil

    return shutil.which(tool) is not None


def cmd_doctor(args) -> int:
    from tauceti_tools.project import checkout_root

    if args.host:
        project_flags = [f"--{f}" for f in ("online", "apply", "json") if getattr(args, f)]
        project_flags += [f"--{f}" for f in ("workflow", "check", "fix") if getattr(args, f)]
        project_flags += ["--field"] * bool(args.field) + ["--no-extras"] * (not args.extras)
        if project_flags:
            raise Die(f"tauceti doctor --host checks this host only; {', '.join(project_flags)} is for project setup")
        return cmd_host_doctor(args)
    root = checkout_root()
    conf = os.environ.get("TAUCETI_CONF")
    if conf or any((root / file).is_file() for file in ("lean-toolchain", "lakefile.toml", "lakefile.lean")):
        # On stderr so --json output stays parseable. Contributors following the install guide often
        # run doctor from their Tau Ceti clone and get the project report instead of the host table.
        subject = os.environ.get("TAUCETI_CONF_SOURCE", conf) if conf else f"the Lean project at {root}"
        print(
            f"tauceti doctor: checking the setup of {subject}. "
            "To check only this host's prerequisites, run `tauceti doctor --host`.",
            file=sys.stderr,
        )
        if problem := _virtualenv_data_problem():
            print(f"tauceti doctor: data root: {problem}", file=sys.stderr)
        from tauceti_tools.cli import main as project_doctor

        flags = ["doctor"]
        if os.environ.get("TAUCETI_CONF"):
            flags.extend(["--conf", os.environ.get("TAUCETI_CONF_SOURCE", os.environ["TAUCETI_CONF"])])
        if not args.extras:
            flags.append("--no-extras")
        for flag in ("online", "apply", "json"):
            if getattr(args, flag, False):
                flags.append("--" + flag)
        for flag in ("workflow", "check", "fix"):
            if getattr(args, flag, None):
                flags.extend(["--" + flag, getattr(args, flag)])
        for field in args.field:
            flags.extend(["--field", field])
        status = project_doctor(flags)
        # The project doctor checks project setup, not this host's gh or its push credential; report
        # the host checks that silently waste whole rounds here too, as the data root check above does.
        if old_gh := gh_too_old():
            print(
                f"tauceti doctor: gh {format_version(old_gh)} is too old for `gh pr edit`; install "
                f"{format_version(GH_MIN_VERSION)} or newer from {GH_INSTALL_URL}",
                file=sys.stderr,
            )
        scope_problem = workflow_scope_missing()
        if scope_problem:
            print(f"tauceti doctor: {_WORKFLOW_SCOPE_MISSING}; run: {WORKFLOW_SCOPE_REFRESH}", file=sys.stderr)
        return status or (1 if problem or old_gh or scope_problem else 0)
    print("For project setup, run tauceti-tools doctor from the content checkout.")
    return cmd_host_doctor(args)


def _gh_version_row() -> tuple[str, bool, str]:
    """Doctor row for the gh release; an unreadable version (a dev build) is not a failure."""
    minimum = format_version(GH_MIN_VERSION)
    version = gh_version()
    if version is None:
        return ("gh version", True, f"unknown; {minimum} or newer is required for `gh pr edit`")
    if version < GH_MIN_VERSION:
        return (
            "gh version",
            False,
            f"{format_version(version)} is too old: `gh pr edit` fails on GitHub's retired Projects (classic) "
            f"API, so rounds cannot update their PRs. Install {minimum} or newer from GitHub's own packages: "
            f"{GH_INSTALL_URL} (distribution packages are often too old)",
        )
    return ("gh version", True, f"{format_version(version)} (needs {minimum} or newer)")


_WORKFLOW_SCOPE_MISSING = (
    "the GitHub token lacks the `workflow` scope, so pushes that change .github/workflows/ "
    "(merging main into a PR branch often does) are rejected after the round's work is done"
)


def _workflow_scope_row() -> tuple[str, bool, str]:
    """Doctor row for the `workflow` OAuth scope; a token that reports no scopes is not a failure."""
    scopes = token_scopes()
    if scopes is None:
        note = (
            "not reported (fine-grained or App token, or GitHub unreachable); "
            "pushes that change workflow files need Workflows: write"
        )
        return ("workflow scope", True, note)
    if "workflow" in scopes:
        return ("workflow scope", True, "present; pushes may change .github/workflows/")
    return ("workflow scope", False, f"{_WORKFLOW_SCOPE_MISSING}. Run: {WORKFLOW_SCOPE_REFRESH}")


def _virtualenv_data_problem() -> str | None:
    """Why the selected data root is unsafe, or None. Doctor fails for established data too."""
    if not legacy_project():
        return None
    from .paths import virtualenv_data

    inside = virtualenv_data(legacy_data_root())
    return f"{inside[0][0]} is inside the virtualenv {inside[0][1]}; move it out" if inside else None


def cmd_host_doctor(args) -> int:
    """Report what the environment can do. The review engine is fetched on demand; a stable Bubble
    install is required only for real ``--bubble`` rounds."""
    cfg = Config.resolve(getattr(args, "worker_id", None))
    rows: list[tuple[str, bool, str]] = []
    rows.append(("gh", _have("gh"), "required"))
    if _have("gh"):
        rows.append(_gh_version_row())
    rows.append(("git", _have("git"), "required"))
    rows.append(("uv/uvx", _have("uvx"), "required (runs tauceti and fetches the review engine)"))
    rows.append(("jq", _have("jq"), "claim.sh needs it"))
    gh_auth = subprocess.run(["gh", "auth", "status"], capture_output=True).returncode == 0
    github_account = os.environ.get("TAUCETI_GITHUB_ACCOUNT")
    gh_note = f"GitHub account: {github_account}" if github_account else "current gh authentication"
    rows.append(("gh auth", gh_auth, gh_note + "; its PRs are the ones the worker tends"))
    if gh_auth:
        rows.append(_workflow_scope_row())
    # Which claim namespace this account gets, and therefore how far its de-duplication reaches. The
    # row is not a failure: the fork always works, it just does not coordinate beyond your own fleet.
    # Deliberately does not resolve the fork, so `doctor` never creates one as a side effect.
    if gh_auth:
        override = os.environ.get("CLAIM_REPO", "").strip()
        if override:
            note = f"$CLAIM_REPO={override} (operator override; every worker pointed here coordinates)"
        elif shared_claims_granted():
            note = f"{CLAIMS} — shared, so you de-duplicate against every operator"
        else:
            note = f"your fork — de-duplicates within your fleet; {CLAIMS} opens on your first merged PR"
        rows.append(("claims", True, note))
    rows.append(("bubble", _have("bubble"), "stable install required for real --bubble rounds"))
    rows.append(("incus", _have("incus"), "bubble's container runtime — only needed for --bubble"))
    rows.append(("lake", _have("lake"), "host authoring (the default) builds with it"))
    from . import shared_mathlib

    shared_ok, shared_note = shared_mathlib.pool_capability()
    rows.append(
        (
            "shared Mathlib",
            shared_ok,
            shared_note + "; required for rounds that need Mathlib (TAUCETI_SHARED_MATHLIB_BUILDS=off blocks them)",
        )
    )
    rows.append(("pi", _have("pi"), "for --agent pi (host) or deepseek/minimax"))
    rows.append(("agy", _have("agy"), "for --agent agy"))
    rows.append(("kiro-cli", _have("kiro-cli"), "for --agent kiro"))
    rows.append(("grok", _have("grok"), "for --agent grok"))
    rows.append(("tmux", _have("tmux"), "optional `tauceti workers tmux` log workspace"))
    codex_creds = codex_dir(cfg.home) / "auth.json"
    rows.append(("codex creds", _safe_exists(codex_creds), str(codex_creds)))
    # Which Codex account those credentials spend under. `codex login status` will not tell you (it
    # prints "Logged in using ChatGPT" and no email) and the model cannot introspect its own account,
    # so for anyone juggling several ChatGPT accounts this row is the only way to see where the money
    # is going. It is also where --account's expected value is read off.
    acct = Quota(cfg).codex_account()
    if acct is not None:
        note = acct.describe()
        if acct.conflict:
            note += " — its identity claims disagree; the credential may be half-written"
        elif acct.email and acct.account_id:
            note += f", id {acct.account_id}"
        rows.append(("codex account", acct.describes_an_account and not acct.conflict, note))
    claude_creds = claude_dir(cfg.home) / ".credentials.json"
    if _safe_exists(claude_creds) or sys.platform != "darwin" or claude_usage_credentials() is not None:
        rows.append(("claude creds", _safe_exists(claude_creds), str(claude_creds)))
    else:
        # macOS keeps Claude creds in the login Keychain, not a file; the pacer reads them there.
        rows.append(
            ("claude creds", _claude_keychain_creds() is not None, 'macOS login Keychain ("Claude Code-credentials")')
        )
    usage_creds = claude_usage_credentials()
    if usage_creds is not None:
        problem = claude_usage_configuration_problem(cfg)
        assertion = (
            "local account fields agree"
            if claude_usage_identity_verified(cfg)
            else ("same-account identity is an operator assertion; no comparable local identity")
        )
        rows.append(
            (
                "claude usage",
                _safe_exists(usage_creds) and not problem,
                problem or f"{usage_creds} (usage only; {assertion}; agent phases checked by work)",
            )
        )
    agy_dir = _agy_source_auth_dir(cfg)
    agy_token = agy_dir / "antigravity-oauth-token"
    agy_state = agy_dir / "jetski_state.pbtxt"
    agy_token_ok = _safe_exists(agy_token)
    agy_state_ok = _safe_exists(agy_state)
    agy_keyring = None if agy_token_ok else _agy_keyring_lookup(agy_dir.parent)
    agy_auth_ok = agy_token_ok or agy_keyring is not None or agy_state_ok
    agy_note = (
        str(agy_token)
        if agy_token_ok
        else (f"OS keyring (service=gemini, username={agy_keyring[0]})" if agy_keyring else str(agy_state))
    )
    rows.append(("agy auth", agy_auth_ok, agy_note))
    kiro_db = kiro_data_dir(cfg.home) / "data.sqlite3"
    rows.append(
        (
            "kiro auth",
            bool((os.environ.get("KIRO_API_KEY") or "").strip()) or _safe_exists(kiro_db),
            "$KIRO_API_KEY" if (os.environ.get("KIRO_API_KEY") or "").strip() else str(kiro_db),
        )
    )
    try:
        grok_auth, grok_problem = grok_credential(os.environ), None
    except Die as error:
        grok_auth, grok_problem = None, str(error)
    rows.append(("grok auth", not grok_problem, grok_problem or str(grok_auth or "$XAI_API_KEY")))
    if legacy_project():
        problem = _virtualenv_data_problem()
        rows.append(("data root", not problem, problem or str(legacy_data_root())))
    bad = 0
    print(f"tauceti doctor — worker '{cfg.wid}'")
    for name, ok, note in rows:
        mark = "ok " if ok else "MISSING"
        if not ok and name in ("gh", "gh version", "git", "uv/uvx", "gh auth", "workflow scope", "data root"):
            bad += 1
        print(f"  [{mark:7}] {name:14} {note}")
    return 1 if bad else 0


def _review_memberships(cfg: Config) -> list:
    """Whether this worker's account signs scoreboards, for each forge the run selects: the GitHub
    account on GitHub and the native one on Forgejo, each against its own forge's signers."""
    from tauceti_tools.forge import ForgeError

    from .github import scoreboard_membership, signer_spec
    from .worker_sources import native_source

    if signer_spec() is None:
        return [True]
    forges = os.environ.get("TAUCETI_WORKER_FORGES", "github")
    answers = []
    if forges != "forgejo":
        answers.append(scoreboard_membership())
    if forges != "github":
        try:
            answers.append(scoreboard_membership(native_source(cfg)))
        except (Die, ForgeError, OSError, ValueError) as error:
            why = error if isinstance(error, Die) else type(error).__name__
            log(f"review: the Forgejo source is unavailable ({why})")
            answers.append(None)
    return answers


def preflight(cfg: Config, opts: RoundOpts) -> None:
    """Fail a round early if its chosen mode can't run, rather than partway through. bubble and the
    review engine are fetched on demand, so we don't require them on PATH (only uvx + a runtime)."""
    if "security-audit" in opts.only:
        for t in ("gh", "git", opts.work_model):
            if not _have(t):
                raise Die(f"security-audit: missing '{t}' on PATH")
        if set(opts.only) == {"security-audit"}:
            return  # Audit-only rounds need no Lake, fork, general agent launcher, or GitHub proxy.
    if opts.work_model == "pi" and not _have(pi_executable()):
        raise Die("preflight: --agent pi needs the native Pi CLI on PATH (see https://pi.dev/)")
    for t in ("gh", "git", "uvx"):
        if not _have(t):
            raise Die(f"preflight: missing '{t}' on PATH")
    # Only authoring/fixing stages build with lake on the host; review runs the fetched-on-demand review
    # engine and never compiles (same reason it's excluded from the fork preflight below). Excluding it
    # keeps a host-default `--only review` worker from being falsely blocked on a machine with no toolchain.
    needs_host_build = any(
        (not _bubble(s, opts)) for s in WORK_TASKS if s not in ("review", "overlap-scan") and want(opts.only, s)
    )
    if needs_host_build:
        from .agents import lake_cache_max_revs

        lake_cache_max_revs(os.environ)
    if needs_host_build and not _have("lake") and not opts.dry_run:
        raise Die(
            "preflight: host authoring (the default) needs an elan/lake toolchain on PATH "
            "(bubble work rounds are refused: they would build a private Mathlib in the container)"
        )
    from .github import UNSEEN, signer_spec

    answers: list = []

    def reviews():
        """Whether Review is selected and this worker's account signs on a forge the run works on."""
        if opts.only and "review" not in opts.only:
            return False
        if not answers:
            answers.extend(_review_memberships(cfg))
        return True in answers

    if opts.only == ["review"] and not reviews():
        if None in answers:
            raise Die(
                f"review: cannot read whether this worker's account is a member of {signer_spec()} (see "
                "the log lines above). The merge queue counts only scoreboards its members post; try "
                "again once the forge answers."
            )
        if UNSEEN in answers:
            raise Die(
                f"review: not reviewing: cannot see the reviewers team {signer_spec()} on Forgejo (the log "
                "lines above say more): the organization lists no team of that name to this worker's "
                "account, so its membership cannot be established. The team is listed again after a "
                "growing wait. The merge queue counts only scoreboards its members post; author, fix and "
                "rebase work needs no membership."
            )
        raise Die(
            f"review: this worker's account is not a member of {signer_spec()} on any forge it works on "
            "(the log lines above name each). The merge queue counts only scoreboards its members post, "
            "so a review from it would be ignored. Reviewers join by invitation; author, fix and rebase "
            "work needs no membership."
        )
    # bubble (the --bubble sandbox) runs each model on untrusted PR content inside an Incus container.
    # Without Incus, bubble fails deep in the round with a terse "Incus is required but not installed";
    # catch it here with a pointer to the two ways out.
    uses_bubble = any(_bubble(s, opts) for s in WORK_TASKS if (reviews() if s == "review" else want(opts.only, s)))
    # Rounds that may push to the contributor's fork (everything except review, which only reads/comments).
    # The fork-PR preflight below is scoped to these so a `--only review` worker is never blocked by it.
    uses_fork = any(_bubble(s, opts) for s in WORK_TASKS if s not in ("review", "overlap-scan") and want(opts.only, s))
    if opts.work_model == "grok" and not opts.dry_run:
        if uses_bubble:
            raise Die("preflight: --agent grok currently supports host mode only; drop --bubble to run on the host.")
        if reviews():
            raise Die(
                "preflight: --agent grok currently supports authoring tasks only (use --skip review or "
                "--only fix,fix-ci,rebase,roadmap,...); native Grok review support awaits TauCetiReview#213."
            )
        grok_process_env()  # Die now, before any claim, without a credential the round can use
    if uses_bubble and opts.work_model == "agy" and not opts.dry_run:
        if not bubble_supports_allow_domain():
            raise Die(
                "preflight: --agent agy with --bubble requires Bubble `--allow-domain` support. "
                f"Update Bubble with `uv tool install --force {BUBBLE_REPO}` or point $TAUCETI_BUBBLE at an updated install."
            )
        _resolve_agy_bubble_binary()
        if _read_agy_oauth_token(cfg) is None:
            raise Die(
                "preflight: --agent agy with --bubble needs an Antigravity OAuth token "
                "(sign in with `agy`, or set $TAUCETI_AGY_HOME with .gemini/antigravity-cli/antigravity-oauth-token)"
            )
    if uses_bubble and not opts.dry_run and not _have("incus"):
        raise Die(
            "preflight: the bubble sandbox needs a working Incus runtime, but `incus` is not on PATH.\n"
            "  bubble runs each model on untrusted PR content inside an Incus container. Either:\n"
            "    - install Incus (https://linuxcontainers.org/incus/), then re-run; or\n"
            "    - drop --bubble to run on this host directly (the default; the agent then\n"
            "      has your full gh credentials and network, so use it only on trusted/disposable machines).\n"
            "  `tauceti doctor` reports this too."
        )
    if uses_bubble and not opts.dry_run and bubble_cmd_is_disposable():
        raise Die(
            "preflight: --bubble needs Bubble installed at a stable path because its auth proxy is a "
            "host-global service; uvx/`uv tool run` environments are disposable. Install it with\n"
            "    uv tool install git+https://github.com/kim-em/bubble.git\n"
            "  or set $TAUCETI_BUBBLE to a stable Bubble executable, then re-run."
        )
    if uses_bubble and not opts.dry_run:
        if os.environ.get("TAUCETI_GITHUB_ACCOUNT") and not bubble_supports_github_account():
            raise Die(
                "preflight: --github-account with --bubble requires account-aware Bubble "
                "(--github-account support in both the CLI and auth proxy). Use host mode or update Bubble."
            )
        bubble_version = installed_bubble_version()
        minimum = KIRO_BUBBLE_MIN_VERSION if opts.work_model == "kiro" else BUBBLE_MIN_VERSION
        if not bubble_version_meets_minimum(bubble_version, minimum):
            found = bubble_version or "unreadable"
            raise Die(
                f"preflight: --bubble needs Bubble {minimum} or newer; found {found}. "
                "Older versions do not fail closed when a requested Lake cache service cannot be "
                "configured. Update the stable install with\n"
                f"    uv tool install --force {BUBBLE_REPO}\n"
                "  or point $TAUCETI_BUBBLE at an updated stable executable, then re-run."
            )
    # The worker authors/fixes from the contributor's fork, handing bubble `--allow-push <fork>` for the
    # fork's git access (kim-em/bubble#320). An older cached bubble rejects that flag only AFTER the model
    # launches — a wasted round — so verify support up front (probes `bubble open --help` once).
    if uses_fork and not opts.dry_run and not bubble_supports_allow_push():
        raise Die(
            "preflight: this bubble is too old for fork-PR authoring — it has no `--allow-push` "
            "(needs kim-em/bubble#320). Install or update Bubble from kim-em/bubble, then re-run "
            "(override the executable with $TAUCETI_BUBBLE)."
        )
    # Work-agent bubble rounds warm both Mathlib's cache and TauCeti's public Lake artifact cache before
    # launching the model. Require Bubble's host-global download proxy rather than exposing the cache's
    # public R2 domain directly to the container.
    if (
        uses_fork
        and not opts.dry_run
        and os.environ.get("TAUCETI_CACHE_SERVICE", "tauceti-public")
        and not bubble_supports_lake_cache_service()
    ):
        raise Die(
            "preflight: this bubble is too old for TauCeti's Lake artifact cache — it has no "
            "`--lake-cache-service`. Install or update Bubble from kim-em/bubble, then re-run "
            "(override the executable with $TAUCETI_BUBBLE)."
        )
    # Having the capability is not the same as the cache being readable through it. Check the endpoint
    # itself, because the round's own fallback is to build TauCeti from source and carry on: a dead
    # cache costs an hour per round and never fails anything, so nothing else would ever report it.
    if uses_fork and not opts.dry_run:
        unreachable = tauceti_cache_unreachable_reason()
        if unreachable:
            raise Die(
                f"preflight: TauCeti's public Lake artifact cache is not readable: {unreachable}. "
                "Every work round would rebuild the library from source instead. Check the bucket's "
                "public access and that TAUCETI_CACHE_DOMAIN still matches the LAKE_CACHE_*_PUBLIC "
                "repository variables on TauCetiProject/TauCeti, then re-run."
            )
    # The CLI may advertise --allow-push while an older live daemon keeps rejecting fork pushes (403).
    # Require a reachable endpoint that advertises the capability, and refresh it safely when needed.
    # Account-selected reviews also require the account-aware daemon.
    if (uses_fork or (uses_bubble and os.environ.get("TAUCETI_GITHUB_ACCOUNT"))) and not opts.dry_run:
        ensure_fork_proxy_current()
    # Any stage that may push (all but review and overlap-scan, host or bubble) can carry main's
    # workflow-file edits into a PR branch, and GitHub refuses those pushes without the `workflow`
    # scope only after the round has spent its inference and build. Unknown scopes do not block, and
    # a Forgejo-only worker never pushes with its GitHub credential.
    pushes = any(want(opts.only, s) for s in WORK_TASKS if s not in ("review", "overlap-scan", "security-audit"))
    github_work = os.environ.get("TAUCETI_WORKER_FORGES") != "forgejo"
    if pushes and github_work and not opts.dry_run and workflow_scope_missing():
        raise Die(
            "preflight: your GitHub token lacks the `workflow` scope, so GitHub will reject any push that "
            "changes .github/workflows/ (merging main into a PR branch often does). Add it with\n"
            f"    {WORKFLOW_SCOPE_REFRESH}\n"
            "  then re-run, or restrict this worker to review with --only review."
        )
    # The same stages run `gh pr edit` for descriptions and labels, which an old gh fails only after
    # the round has spent its inference. This reads the host's gh; a --bubble round's agent uses the
    # container's own gh. An unknown version does not block, and a Forgejo-only worker edits its PRs
    # through the Forgejo API, never GitHub's.
    if pushes and github_work and not opts.dry_run and (old := gh_too_old()):
        raise Die(
            f"preflight: gh {format_version(old)} is too old; `gh pr edit` fails on GitHub's retired Projects "
            f"(classic) API, so this round could not update its PR. Install gh {format_version(GH_MIN_VERSION)} "
            f"or newer from GitHub's own packages ({GH_INSTALL_URL}; distribution packages are often too old), "
            "then re-run, or restrict this worker to review with --only review."
        )


def cli_main() -> int:
    """Console-script entry point (also used by ./tauceti). Maps the worker's exceptions to exit codes."""
    from tauceti_tools.project import conf_argument

    take_halt_channel()
    _, arguments = conf_argument(sys.argv[1:])
    if arguments[:1] == ["_targets-inspect"]:
        # Fleet's offline parser must not repair installed scripts or write failure/runtime
        # records merely because an operator is validating a proposed list.
        try:
            return main() or 0
        except Die as error:
            print(f"tauceti: {error}", file=sys.stderr)
            return 2
    # A service has no login shell to provide NIX_SSL_CERT_FILE, and uv's standalone CPython may not
    # know the host's CA-bundle path. Repair the process environment before quota telemetry and child
    # launches; this also gives other TLS-using subprocesses the same host trust store.
    if ensure_ssl_cert_file() is None:
        log("no system CA bundle found; set SSL_CERT_FILE if TLS verification fails")
    _ensure_scripts_executable()
    if sys.platform == "linux":
        os.environ.pop("LEAN_SYSROOT", None)
        os.environ["LAKE_OVERRIDE_LEAN"] = "true"
        os.environ["LEAN"] = str(HERE / "scripts/tauceti-lean")
        scripts = str(HERE / "scripts")
        if scripts not in os.get_exec_path():
            os.environ["PATH"] = scripts + os.pathsep + os.environ.get("PATH", "")
    from .github_transport import blocking_event_since

    started = time.time()

    def github_pause(error, retry_at=None):
        log(str(error))
        failure = getattr(error, "failure", None) or {}
        report_runtime(
            "waiting-github",
            detail=str(error),
            next_action_at=retry_at,
            failure_reason=None,
            failure_code=None,
            failure_log=None,
            # Prepared for status readers: which dependency, and its concrete sanitized cause.
            wait_dependency=failure.get("dependency"),
            wait_reason=failure.get("reason"),
            wait_detail=failure.get("detail") or None,
            wait_cached=failure.get("cached"),
        )
        return EX_GITHUB_WAIT

    try:
        return main() or 0
    except GitHubUnavailable as e:
        return github_pause(e, e.retry_at)
    except AuthenticationWait as e:
        log(f"waiting for credentials ({e.reason}): {e}")
        report_runtime(
            "waiting-auth",
            detail=str(e),
            auth_reason=e.reason,
            next_action_at=None,
            failure_reason=None,
            failure_code=None,
            failure_log=None,
        )
        return EX_AUTH_WAIT
    except Halted as e:
        log(f"halted ({e.reason}): {e}")
        send_halt(e)  # A loop's round: the loop stops on this even if the record could not be written.
        report_failure(str(e), code=EX_HALTED)
        record = halt_file()
        report_runtime(
            "halted",
            detail=str(e),
            halt_reason=e.reason,
            halt_file=str(record) if record else None,
            next_action_at=None,
        )
        return EX_HALTED
    except Die as e:
        event = blocking_event_since(started)
        if event:
            return github_pause(e, event.get("reset"))
        log(str(e))
        report_failure(str(e), code=1)
        return 1
    except (ProgressPreparationUnavailable, BuildCacheWait) as e:
        # A deferral before any paid work: no failure, and the loop selects other work.
        log(str(e))
        report_runtime(
            e.state,
            detail=str(e),
            next_action_at=e.retry_at,
            failure_reason=None,
            failure_code=None,
            failure_log=None,
        )
        return EX_DOCUMENTATION_WAIT
    except AdmissionUnavailable as e:
        log(str(e))
        report_runtime(
            e.state,
            detail=str(e),
            failure_reason=None,
            failure_code=None,
            failure_log=None,
        )
        return EX_ADMISSION_WAIT
    except ClaimCollision as e:
        event = blocking_event_since(started)
        if event:
            return github_pause(e, event.get("reset"))
        log(str(e))
        report_runtime("idle", detail=str(e), failure_reason=None, failure_code=None, failure_log=None)
        return EX_CLAIM_COLLISION
    except NoProgress as e:
        event = blocking_event_since(started)
        if event:
            return github_pause(e, event.get("reset"))
        log(str(e))
        report_failure(str(e), code=EX_NOPROGRESS, log_file=getattr(e, "log_file", None))
        return EX_NOPROGRESS
    except WorkersError as e:
        print(f"tauceti workers: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    except Exception as e:  # noqa: BLE001 - an unexpected crash still leaves a one-line reason
        # The traceback is for debugging; the log line and the published failure are what the loop
        # and status views show, so a crashed round never reads as a bare "exited with status 1".
        traceback.print_exc()
        what = "round" if sys.argv[1:2] == ["_round"] else "tauceti"
        reason = f"{what} crashed: {type(e).__name__}: {one_line(str(e))}"
        log(reason)
        report_failure(reason, code=1)
        return 1


def _ensure_scripts_executable() -> None:
    """A wheel install drops the execute bit on the bundled scripts/ wrappers; restore it so the agents
    can run git-safe-push / gh-safe-pr-create / claim.sh on PATH. Cheap and idempotent."""
    for f in (
        "claim.sh",
        "git-safe-push",
        "gh-safe-pr-create",
        "tauceti-verify",
        "tauceti-local-axioms",
        "tauceti-local-lint",
        "tauceti-local-checks",
        "tauceti-lean",
        "lean",
    ):
        p = HERE / "scripts" / f
        try:
            if p.exists() and not os.access(p, os.X_OK):
                p.chmod(0o755)
        except OSError:
            pass
