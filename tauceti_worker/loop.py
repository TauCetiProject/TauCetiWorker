"""tauceti_worker.loop — the driver loop: pace against quota, run one round as a child under a hard
timeout, then settle (short pause if productive, escalating back-off otherwise)."""

from __future__ import annotations

import contextlib
import math
import os
import signal
import subprocess
import sys
import time

from .agents import resolve_authoring_profile
from .budget import ACCOUNTING_ERRORS, Budget, BudgetError, admission_pause
from .claude_api import api_mode
from .config import Config, Halted, NoProgress, log, one_line
from .constants import (
    BACKOFF_BASE,
    BACKOFF_MAX,
    DRAIN_SIGNAL,
    EX_ADMISSION_WAIT,
    EX_AUTH_WAIT,
    EX_CLAIM_COLLISION,
    EX_DOCUMENTATION_WAIT,
    EX_GITHUB_WAIT,
    EX_HALTED,
    EX_NOPROGRESS,
    GH_MIN_BUDGET,
    INTERROUND,
    OPENROUTER_MODELS,
    POLL,
)
from .fleet_capacity import admission_reason as fleet_admission_reason
from .github import github_budget
from .github_state import enabled as github_state_enabled
from .identity import await_credentials, halt_file, write_halt
from .quota import Provider, Quota, _hours, _unavail_reason, claude_usage_credentials, quota_line
from .quota_wait import QuotaWait
from .round import run_round_subprocess
from .runtime_status import report_runtime, runtime_snapshot


class _LoopTerminated(KeyboardInterrupt):
    """SIGTERM translated to the same teardown path as Ctrl-C, with the right exit code."""


class _LoopDrained(KeyboardInterrupt):
    """SIGUSR1 outside a round: a graceful restart found the loop between rounds."""


def _recheck_in(prov: Provider | None, now: float) -> int:
    """How long until it is worth reading this provider's usage again, while waiting for quota.

    Wake at a known telemetry deadline, rounded UP so an early wake cannot turn a
    remaining fraction of a second into another full poll interval. Long waits are
    revisited hourly without bypassing the fetcher's persisted cooldown."""
    if prov is None:
        return POLL
    if prov.telemetry_unavailable and prov.next_eligible:
        # An observed exhaustion may reset before the telemetry endpoint permits a
        # retry. Re-evaluate it then; --ignore-quota can resume without another fetch.
        deadline = math.ceil(prov.next_eligible - now)
        if prov.retry_after and math.isfinite(prov.retry_after) and prov.retry_after > 0:
            deadline = min(deadline, math.ceil(prov.retry_after))
        return max(1, min(deadline, 3600))
    if prov.retry_after and math.isfinite(prov.retry_after) and prov.retry_after > 0:
        floor = 1 if prov.telemetry_unavailable or prov.rate_limited or prov.model_refusal else POLL
        return max(floor, min(math.ceil(prov.retry_after), 3600))
    if prov.next_eligible:
        return max(POLL, min(int(prov.next_eligible - now) + 5, 3600))
    return POLL


def cmd_loop(args, cfg: Config, *, only: list[str], agent: str, prs: tuple[int, ...] = ()) -> int:
    """The driver: pace against quota (codex preferred), run ONE round as a child under a hard timeout,
    then settle (short pause if productive, escalating back-off otherwise). Ctrl-C stops the current
    round and exits. Keeps the escalating back-off that stopped ~700 no-op rounds hammering a
    rate-limited GitHub."""
    unpaced = agent in OPENROUTER_MODELS or agent in {"kiro", "grok", "pi"} or api_mode()
    pi_profile = getattr(args, "pi_profile", None)
    if agent == "pi" and pi_profile is None:
        pi_profile = resolve_authoring_profile(
            agent,
            cli_provider=getattr(args, "provider", None),
            cli_model=getattr(args, "author_model", None),
            cli_effort=getattr(args, "author_effort", None),
        )
    ignore_quota = getattr(args, "ignore_quota", False)
    bubble = getattr(args, "bubble", False)
    quota_cmd = getattr(args, "quota_cmd", None)
    targeted = f" pr={','.join(str(n) for n in prs)}" if prs else ""
    log(
        f"loop start: worker={cfg.wid} only={','.join(only) or '(all)'}{targeted} "
        f"agent={agent}{' [bubble]' if bubble else ''}"
    )
    report_runtime(
        "idle",
        detail="loop started",
        phase=None,
        target=None,
        roadmap_focus=None,
        roadmap_target=None,
        next_action_at=None,
        authoring=None,  # a new loop's sources or limits may differ; its first round reports afresh
    )
    streak = 0
    admission_streak = 0
    collision_streak = 0
    previous_sigterm = signal.getsignal(signal.SIGTERM)
    previous_drain = signal.getsignal(DRAIN_SIGNAL)
    quota_wait = QuotaWait(cfg, agent)
    # Rounds are all-or-nothing, so a restart must never interrupt one. While a round runs the drain
    # request is only recorded; between rounds (sleeping, waiting for quota, budget or GitHub, or
    # selecting work) it ends the loop at once, so an idle worker restarts promptly.
    drain = {"requested": False, "in_round": False, "raised": False}

    def terminate(_signum, _frame) -> None:
        # run_round_subprocess catches KeyboardInterrupt and tears down the round's process
        # group before re-raising, so use that same proven cleanup path for Compose SIGTERM.
        raise _LoopTerminated

    def request_drain(_signum, _frame) -> None:
        drain["requested"] = True
        # The wrapper repeats its request; only the first one may unwind the loop.
        if not drain["in_round"] and not drain["raised"]:
            drain["raised"] = True
            raise _LoopDrained

    signal.signal(signal.SIGTERM, terminate)
    signal.signal(DRAIN_SIGNAL, request_drain)
    from . import background_relink

    relinking = None  # The between-rounds relink child, if one is running.
    try:
        while True:
            if drain["requested"]:
                raise _LoopDrained
            from .config import rotate_console_log

            rotate_console_log()
            if reason := fleet_admission_reason(cfg.wid):
                # Between rounds: no prepared launch is held, even if a killed round left the mark.
                report_runtime(
                    "waiting-capacity", detail=reason, next_action_at=time.time() + 5, launch_held_since=None
                )
                time.sleep(5)
                continue
            if api_mode() and os.environ.get("TAUCETI_USE_BUDGET") == "1":
                snapshot = Budget().runtime_snapshot(worker=cfg.wid)
                reason = admission_pause(snapshot, worker=cfg.wid) if snapshot else None
                blocked = reason is not None
                if blocked:
                    with contextlib.suppress(*ACCOUNTING_ERRORS):
                        Budget().refresh_waiter(cfg.wid)
                if blocked:
                    wake = snapshot.get("funding_at")
                    if reason == "API throughput cooldown":
                        waiter = next((item for item in snapshot.get("waiting", []) if item["worker"] == cfg.wid), {})
                        wake = snapshot.get("cooldowns", {}).get(waiter.get("model"))
                    limit = 60 if reason in ("waiting for funding", "API throughput cooldown") else 5
                    nap = max(1, min(limit, (wake - time.time() + 1) if wake else limit))
                    report_runtime("waiting-budget", detail=reason, budget=snapshot, next_action_at=time.time() + nap)
                    time.sleep(nap)
                    continue
            report_runtime(
                "checking-quota",
                detail="checking provider availability",
                phase=None,
                target=None,
                roadmap_focus=None,
                roadmap_target=None,
                failure_reason=None,
                failure_code=None,
                failure_log=None,
            )
            # Decide provider availability using the common quota verdict.
            if unpaced:
                model = agent  # explicit unpaced provider; no subscription quota wait
            elif ignore_quota and not quota_cmd:
                # An explicit pacing override may run through a transient telemetry outage.
                # Known exhaustion, auth failures and malformed readings still block. Actual
                # model refusals stop the round and use the existing no-progress backoff.
                if agent == "auto":
                    raise SystemExit("--ignore-quota --loop needs an explicit --agent (codex/claude)")
                _chosen, snap = choose_model(cfg, agent, quota_cmd, refresh=True, renew=True, _wait=quota_wait)
                prov = snap.get(agent)
                verdict = _ignore_quota_verdict(_chosen, prov)
                if verdict == "wait":
                    why = prov.error if (prov and prov.error) else (_unavail_reason(prov)[1] if prov else "unavailable")
                    nap = _recheck_in(prov, time.time())
                    if quota_wait.deadlines:
                        nap = max(0, math.ceil(quota_wait.recheck_at() - time.time()))
                    # A loop DOES wait this out, so the wording stays — but a rejected credential is not
                    # something waiting fixes, and an unattended loop can poll on one indefinitely, so
                    # name the command that ends it here too.
                    log(
                        f"quota: {agent} hard-blocked ({why}) — --ignore-quota still waits out a hard "
                        f"block; sleeping {nap}s{_credential_hint(agent, prov)}"
                    )
                    report_runtime("waiting-quota", detail=why, next_action_at=time.time() + nap)
                    _wait_for_quota(quota_wait, nap, quota_cmd)
                    continue
                if verdict == "over-pace":
                    log(f"quota: {agent} over-pace; --ignore-quota set — running anyway")
                elif verdict == "telemetry-unavailable":
                    log(f"quota: {agent} usage telemetry temporarily unavailable; --ignore-quota set — attempting work")
                model = agent
            else:
                model, snap = choose_model(cfg, agent, quota_cmd, refresh=True, renew=True, _wait=quota_wait)
                if model is None:
                    # Wake for whichever provider can change first. An idle/unknown alternative may
                    # become usable at the next poll, so another provider's distant reset or long
                    # Retry-After must not hide that. Waking early for one provider cannot re-trip
                    # another's rate limit: the pacer will not ask an endpoint that is still cooling
                    # down after a 429 (Quota._cooldown_left), it reuses the last answer instead. A
                    # pace-blocked window reports when the budget overtakes its usage, which is usually
                    # well before its reset, so a long wait sleeps to the line, not past it.
                    now = time.time()
                    nap = min((_recheck_in(p, now) for p in snap.values()), default=POLL)
                    if quota_wait.deadlines:
                        nap = max(0, math.ceil(quota_wait.recheck_at() - now))
                    # Neither destination renders Rich markup: log() writes to stderr and a file, and a
                    # runtime-status detail is read back as data.
                    waiting = quota_line(snap, markup=False)
                    log(f"quota: {waiting} — sleeping {nap}s")
                    report_runtime("waiting-quota", detail=waiting, next_action_at=time.time() + nap)
                    _wait_for_quota(quota_wait, nap, quota_cmd)
                    continue

            quota_wait.reset()
            # Mirrored discovery owns a separate read quota. Only a recorded
            # exhaustion of direct REST should pause a mirrored worker: fresh
            # dispatch reads and publication still need that credential. Unknown
            # quota and a low direct GraphQL pool must not block the mirror.
            mirrored = github_state_enabled()
            if mirrored:
                from .github_transport import observed_budget, scope

                # gh's credential store has no transport identity to persist
                # observations under. Retain its existing preflight probe;
                # a failed probe remains unknown and never prevents launch.
                gb = observed_budget() if scope() else github_budget()
            else:
                gb = github_budget()
            buckets = ("core",) if mirrored or set(only) == {"overlap-scan"} else ("core", "graphql")
            minimum = 1 if mirrored else GH_MIN_BUDGET
            low = {k: v for k, v in (gb or {}).items() if k in buckets and v[0] < minimum}
            if low:
                from .github_transport import reset_jitter

                reset = max(v[1] for v in low.values())
                # Every loop on the account waits for the same reset; spread their relaunches.
                nap = max(POLL, min(reset - int(time.time()) + 5 + int(reset_jitter()), 3600))
                detail = ", ".join(f"{k}={gb[k][0]}" for k in low)
                log(
                    f"github: REST budget low ({detail} remaining < {minimum}) — "
                    f"waiting {nap}s for the reset before launching a round"
                )
                report_runtime("waiting-github", detail=detail, next_action_at=time.time() + nap)
                time.sleep(nap)
                continue

            # 2) Run ONE round as a child in its own process group, under the hard timeout.
            from .worker_sources import forgejo_identity, selection_arguments

            tail = ["--worker-id", cfg.wid, *selection_arguments()]
            if overlap_batch := os.environ.get("TAUCETI_OVERLAP_BATCH_COMMITS"):
                tail += ["--overlap-batch-commits", overlap_batch]
            if api_mode():
                tail += ["--claude-billing", "api"]
                if os.environ.get("TAUCETI_USE_BUDGET") == "1":
                    tail.append("--budget")
                if keyfile := os.environ.get("TAUCETI_ANTHROPIC_KEY_FILE"):
                    tail += ["--anthropic-api-key-file", keyfile]
            if only:
                tail += ["--only", ",".join(only)]
            # --pr must travel to the child for the same reason --account does: the child is what
            # surveys and picks, this argv is built explicitly rather than inherited, and a targeting
            # flag omitted here would turn every round of a `--loop --pr` into a free-running one.
            if prs:
                tail += ["--pr", ",".join(str(n) for n in prs)]
            if model:
                tail += ["--agent", model, "--loop-paced"]  # soft pacing already decided by the parent
                if ignore_quota:
                    tail.append("--ignore-quota")  # only the operator grants outage permission
            # Audit-capable workers use a fixed Luna/Haiku inspection profile and reject
            # authoring overrides. Their maintenance fallback resolves its normal defaults.
            if model and "security-audit" not in only:
                profile = pi_profile or resolve_authoring_profile(
                    model,
                    cli_model=getattr(args, "author_model", None),
                    cli_effort=getattr(args, "author_effort", None),
                )
                # Pin the exact parent-resolved profile into the isolated child. The
                # child must not re-read a different HOME or upstream CLI default. Preserve fallback
                # provenance separately: --author-model alone looks like an operator pin to the child.
                tail += ["--author-model", profile.model]
                if profile.inference_provider:
                    tail += ["--provider", profile.inference_provider]
                if profile.effort:
                    tail += ["--author-effort", profile.effort]
                if profile.fallback_models:
                    tail += ["--resolved-author-fallback-model", ",".join(profile.fallback_models)]
            # --account must travel to the child: the child is what actually spends, and this argv is
            # built explicitly rather than inherited, so a flag omitted here is a check that silently
            # does not happen for the entire loop.
            account = getattr(args, "account", None)
            if account:
                tail += ["--account", account]
            github_account = getattr(args, "github_account", None)
            if github_account:
                tail += ["--github-account", github_account]
            if bubble:
                tail.append("--bubble")
            source = getattr(args, "source", None)
            if source is not None:
                tail += ["--source", source]
            report_runtime(
                "surveying",
                detail="selecting the next work unit",
                next_action_at=None,
                launch_held_since=None,
                wait_dependency=None,
                wait_reason=None,
                wait_detail=None,
                wait_cached=None,
            )
            drain["in_round"] = True
            try:
                rc = run_round_subprocess(tail)
            except Halted as halt:
                # The round reported its verdict directly, so a record it could not write (a full
                # state filesystem) does not turn the halt into a retry. Try the record once more.
                record = halt_file()
                if record is not None and not record.exists():
                    write_halt(record, halt)
                log(f"round halted on a forge identity ({halt.reason}) — stopping the loop")
                return EX_HALTED
            finally:
                drain["in_round"] = False
            if rc == EX_HALTED:
                record = halt_file()
                if record is not None and record.exists():
                    # Another round would ask the forge the same question.
                    log("round halted on a forge identity — stopping the loop")
                    return EX_HALTED
                # A round's agent or review engine can exit with this status too; only a round's own
                # halt, reported above or recorded, stops the loop.
                log(f"round exited {rc} without a halt record; treating it as a failed round")
                rc = 1
            if drain["requested"]:
                log(f"round finished (rc={rc}); restart requested, exiting at the round boundary")
                raise _LoopDrained
            if rc == EX_AUTH_WAIT and (github_account or forgejo_identity()):
                # An agent's own status 85 costs one wait and one fresh identity check, nothing more.
                from .config import AuthenticationWait

                streak = 0
                paused = runtime_snapshot()
                fallback = "github:invalid-credentials" if github_account else "forgejo:invalid-credentials"
                reason = str(paused.get("auth_reason") or fallback)
                forge, _, verdict = reason.partition(":")
                # The round's pinned credential was rejected; look it up afresh in this process, so
                # the next round inherits a credential the forge accepts.
                login = await_credentials(
                    github_account,
                    AuthenticationWait(
                        verdict,
                        str(paused.get("detail") or f"the round's {forge} credential was rejected"),
                        forge=forge,
                    ),
                )
                if github_account:
                    args.github_account = login
                continue
            # Off the next round's critical path: that round stops it before touching a checkout.
            if getattr(cfg, "state", None) is not None:
                relinking = background_relink.start(cfg.state, relinking)
            if rc == EX_CLAIM_COLLISION:
                streak = 0
                collision_streak += 1
                # First collision reselects immediately. Repeated all-busy passes get only
                # a tiny capped pause to avoid hammering shared claims or GitHub.
                nap = min(30, 5 * (collision_streak - 1))
                report_runtime(
                    "idle", detail="work candidates unavailable; selecting other work", next_action_at=time.time() + nap
                )
                if nap:
                    time.sleep(nap)
                continue
            collision_streak = 0
            if rc == EX_DOCUMENTATION_WAIT:
                streak = 0
                paused = runtime_snapshot()
                report_runtime(
                    paused.get("state") or "waiting-documentation",
                    detail=paused.get("detail") or "progress preparation deferred; selecting other work",
                    next_action_at=paused.get("next_action_at"),
                )
                time.sleep(5)
                continue
            if rc == EX_ADMISSION_WAIT:
                paused = runtime_snapshot()
                reason = fleet_admission_reason(cfg.wid)
                waiting = paused.get("state") in (
                    "waiting-capacity",
                    "waiting-budget",
                    "waiting-storage",
                    "waiting-resource",
                )
                state = "waiting-capacity" if reason else (paused["state"] if waiting else "waiting-budget")
                admission_streak = admission_streak + 1 if state in ("waiting-budget", "waiting-resource") else 0
                nap = 60 if state == "waiting-storage" else min(60, 5 * (1 << min(max(0, admission_streak - 1), 4)))
                if state == "waiting-resource":
                    nap = min(300, 30 * (1 << min(max(0, admission_streak - 1), 4)))
                with contextlib.suppress(BudgetError, OSError):
                    if api_mode():
                        Budget().refresh_waiter(cfg.wid)
                report_runtime(
                    state,
                    detail=reason or (paused.get("detail") if waiting else None) or "rechecking local API admission",
                    next_action_at=time.time() + nap,
                    launch_held_since=None,
                    failure_reason=None,
                    failure_code=None,
                    failure_log=None,
                )
                time.sleep(nap)
                continue
            admission_streak = 0

            if rc == EX_GITHUB_WAIT:
                streak = 0
                paused = runtime_snapshot()
                retry_at = paused.get("next_action_at")
                now = time.time()
                nap = (
                    max(1, retry_at - now + 1) if isinstance(retry_at, (int, float)) and math.isfinite(retry_at) else 5
                )
                reason = paused.get("detail") or "GitHub publication recovery pending"
                # A native source survey waits through the same exit status; name the forge it waits on.
                forge = "forgejo" if paused.get("wait_dependency") == "source-forge" else "github"
                log(f"{forge}: {reason} — rechecking after {nap:.1f}s")
                report_runtime(
                    "waiting-github",
                    detail=reason,
                    next_action_at=now + nap,
                    failure_reason=None,
                    failure_code=None,
                    failure_log=None,
                )
                time.sleep(nap)
                continue

            # 3) Settle: productive → short pause; no-progress/timeout/error → escalating back-off.
            if rc == 0:
                streak = 0
                report_runtime(
                    "idle",
                    detail="round completed",
                    phase=None,
                    target=None,
                    roadmap_focus=None,
                    roadmap_target=None,
                    next_action_at=time.time() + INTERROUND,
                )
                time.sleep(INTERROUND)
            else:
                streak += 1
                nap = min(BACKOFF_BASE * (1 << min(streak, 5)), BACKOFF_MAX)
                tag = "timed out" if rc in (124, 137) else ("no progress" if rc == EX_NOPROGRESS else f"rc={rc}")
                failed = runtime_snapshot()
                published = failed.get("failure_reason")
                reason = (
                    str(published)
                    if published
                    else ("round timed out" if rc in (124, 137) else f"round exited with status {rc}")
                )
                why = f": {one_line(str(published))}" if published else ""
                if failed.get("failure_log"):
                    why += f" (log: {failed['failure_log']})"
                log(f"round {tag}{why}; no-progress streak={streak} — backing off {nap}s")
                report_runtime(
                    "backoff",
                    detail=reason,
                    phase=failed.get("phase"),
                    target=failed.get("target"),
                    next_action_at=time.time() + nap,
                )
                time.sleep(nap)
    except _LoopDrained:
        log("loop drained for restart; stopping between rounds")
        return 0
    except _LoopTerminated:
        log("loop terminated — stopping")
        return 143
    except KeyboardInterrupt:
        log("loop interrupted — stopping")
        return 130
    finally:
        background_relink.finish(relinking)
        report_runtime("stopping", detail="loop stopping", phase=None, target=None, next_action_at=None)
        signal.signal(signal.SIGTERM, previous_sigterm)
        signal.signal(DRAIN_SIGNAL, previous_drain)


def _ignore_quota_verdict(chosen: str | None, prov: Provider | None) -> str:
    """What --ignore-quota does with the pacer snapshot for its pinned agent — applied both by the loop
    between rounds and by the round deciding what it will launch.

    --ignore-quota overrides pacing and transient telemetry outages:
      "run"       — the provider is available (under pace), launch as usual.
      "over-pace" — a SOFT block: real quota remains, we are only ahead of the burn line. This is the
                    block --ignore-quota exists to override, so launch anyway.
      "telemetry-unavailable" — explicitly classified transient failure; try useful work.
      "wait"      — exhaustion, auth/configuration failures, or an unreadable quota response.
    """
    if chosen is not None:
        return "run"
    if prov is not None and prov.telemetry_unavailable and not any(w.status == "exhausted" for w in prov.windows):
        return "telemetry-unavailable"
    soft = prov is not None and _unavail_reason(prov)[0]
    return "over-pace" if soft else "wait"


def choose_model(
    cfg: Config,
    agent: str,
    quota_cmd: str | None,
    *,
    refresh: bool = False,
    renew: bool = False,
    _wait: QuotaWait | None = None,
) -> tuple[str | None, dict]:
    """Decide which model to run now. With --quota-cmd / TAUCETI_QUOTA_CMD set, consult that external
    command instead of the built-in pacer (the escape hatch for e.g. a multi-account scheme): run
    `<quota_cmd> <agent>`; its first stdout token is the model to run
    (codex/claude/kiro/deepseek/minimax)
    or empty = none available. Otherwise use the self-contained pacer.

    This is a pure READ: choosing a model never spends quota. In particular an `auto` selection that
    inspects Claude and then picks codex makes no Claude request. `renew` is separate from that promise
    and off by default — it lets a caller that is about to run something rotate an expiring Claude or
    Codex access token, which spends no quota but does consume the operator's single-use refresh token."""
    if quota_cmd:
        import shlex

        r = subprocess.run(shlex.split(quota_cmd) + [agent], capture_output=True, text=True)
        out = (r.stdout or "").split()
        model = out[0] if (r.returncode == 0 and out) else None
        if model == "pi" and agent != "pi":
            log("quota command selected Pi; select it explicitly with --agent pi")
            model = None
        return (model or None), {"quota-cmd": Provider("quota-cmd", bool(model), model)}
    quota = Quota(cfg)
    baseline, options = _wait.prepare(quota) if _wait else ({}, {})
    result = quota.choose(None if agent == "auto" else agent, refresh=refresh, renew=renew, **options)
    if _wait:
        _wait.selected(quota, result[1], baseline, _recheck_in)
    return result


def _wait_for_quota(wait: QuotaWait, nap: float, quota_cmd: str | None):
    if quota_cmd or not wait.deadlines:
        time.sleep(nap)
    else:
        # Keep the manager's actual retry timestamp; local checks do not move it.
        report_runtime(next_action_at=wait.recheck_at())
        wait.wait()


def _credential_hint(agent: str, prov: Provider | None) -> str:
    """What to do about a provider that refused the credential, or "" when that is not what happened.

    A 401 is not a quota condition and waiting does not fix it: something has to renew the token. The
    worker will not do that behind the operator's back — refresh tokens are single-use, so rotating one
    can log out an interactive session sharing it — which leaves two doors, and this says so rather than
    reporting a wait that would never end."""
    error = (prov.error if prov else None) or ""
    # Match what THIS pacer writes, not any text mentioning a token: each provider phrases its own
    # refusal (see Quota.codex / Quota._claude_pass), and a transport error that happens to carry `401`
    # or "token expired" from something in between is not our credential being rejected.
    if "usage HTTP 401" not in error and "token expired; refresh left to the operator" not in error:
        return ""
    if agent != "claude":
        return (
            ". Run `codex login` to renew the credential, or set $TAUCETI_CODEX_AUTO_REFRESH=1 to let an"
            " unattended worker rotate it (see docs/quota.md)"
        )
    usage = claude_usage_credentials()
    if usage is not None:
        return (
            f". Sign in again to the usage login at {usage}, or --auto-refresh to let an unattended worker"
            " rotate it (see docs/quota.md)"
        )
    if sys.platform == "darwin":
        # The Keychain is the store here and the worker never writes it, so --auto-refresh does nothing
        # and offering it would send the operator after a flag that cannot help.
        return ". Run `claude` to renew the Keychain credential"
    return (
        ". Run `claude` to renew the credential, or --auto-refresh to let an unattended worker rotate it"
        " (see docs/quota.md)"
    )


def _retry_hint(prov: Provider | None) -> str:
    """When it is worth coming back, for a round that is about to exit rather than wait: the endpoint's
    own Retry-After if it gave one, else the moment the blocking window frees. Empty when the snapshot
    says nothing about timing — better silent than invented."""
    after = prov.retry_after if prov else None
    if not after and prov and prov.next_eligible:
        after = prov.next_eligible - time.time()
    if not after or after <= 0:
        return ""
    if after < 60:
        return f"; retry in ~{max(1, round(after))}s"
    return f"; retry in ~{round(after / 60)}m" if after < 90 * 60 else f"; retry in ~{_hours(after)}"


def resolve_work_model(
    cfg: Config,
    agent: str,
    *,
    dry: bool,
    ignore_quota: bool,
    quota_cmd: str | None = None,
    fresh: bool = False,
    already_paced: bool = False,
) -> str:
    """Resolve the provider for ordinary work using the common quota verdict.

    `fresh` forces the usage read rather than accepting a cached one. A cached reading is only evidence
    about the moment it was taken (see Quota._claude_pass), so where nothing has just refreshed it — a
    one-shot `tauceti work` — this is the difference between deciding on current telemetry and refusing
    on an hour-old verdict. A `_round` child leaves it off: the loop driver refreshed seconds ago, and
    re-fetching would only ask the same question twice.

    --ignore-quota still reads usage and respects known hard blocks. A transient
    telemetry outage alone does not prevent an explicitly unpaced attempt.
    `already_paced` carries only the parent's soft pacing decision, never outage permission."""
    if dry:
        return agent
    if agent in OPENROUTER_MODELS or agent in {"kiro", "grok", "pi"}:
        return agent
    if ignore_quota and not quota_cmd and agent == "auto":
        raise SystemExit(
            "--ignore-quota needs an explicit paced --agent (codex/claude/agy); 'auto' can't choose without the pacer"
        )
    # The round is deciding what it will actually launch, so the token it hands the agent must be live.
    chosen, snap = choose_model(cfg, agent, quota_cmd, refresh=fresh, renew=True)
    if (ignore_quota or already_paced) and not quota_cmd:
        # Match the loop's decision, including telemetry-only failures.
        verdict = _ignore_quota_verdict(chosen, snap.get(agent))
        if verdict == "telemetry-unavailable" and not ignore_quota:
            verdict = "wait"
        if verdict == "wait":
            prov = snap.get(agent)
            why = prov.error if (prov and prov.error) else (_unavail_reason(prov)[1] if prov else "unavailable")
            # This round exits rather than sleeping — a loop parent is what waits — so say when to come
            # back rather than implying the round will hold the line itself. An expired credential is
            # the case an operator can fix in one command, and this used to be that command: the round
            # skipped the read, launched, and the agent CLI renewed on its way up. It no longer does, so
            # the message has to hand the recovery back.
            fix = _credential_hint(agent, prov)
            override = "--ignore-quota" if ignore_quota else "loop pacing handoff"
            raise NoProgress(
                f"{agent} hard-blocked ({why}) — {override} overrides pacing, not availability; "
                f"not launching this round{fix or _retry_hint(prov)}"
            )
        if verdict == "over-pace":
            why = "--ignore-quota set" if ignore_quota else "loop already paced this round"
            log(f"quota: {agent} over-pace; {why} — running anyway")
        elif verdict == "telemetry-unavailable":
            log(f"quota: {agent} usage telemetry temporarily unavailable; --ignore-quota set — attempting work")
        return agent
    if chosen is None:
        raise NoProgress(f"no model under pace right now (agent={agent}) — nothing to run this round")
    return chosen
