"""tauceti_worker.round — round lifecycle: the per-worker lock, signal/cleanup handling, the
branch-claim heartbeat, and the loop→child round spawn with process-group teardown."""

from __future__ import annotations

import atexit
import fcntl
import os
import signal
import subprocess
import sys
import threading
import time

from . import claim_outage
from .config import ClaimCollision, Config, Die, GitHubUnavailable, log
from .constants import CLAIM_HEARTBEAT_S, CLAIM_TTL_S, EX_HALTED, ROUND_LOCK_WAIT, ROUND_TIMEOUT
from .github import claims_repo
from .identity import HALT_CHANNEL, receive_halt
from .paths import CLAIM_SH, self_argv, self_env

# ============================================================================
# Round lifecycle — flock (one round per worker), signal handling, cleanup, and
# the loop→child spawn with process-group teardown.
#
# Python's default close_fds=True means children never inherit the round.lock fd,
# so the old shell worker's hand-managed `9>&-` fd-leak fix (commit 3e4828b) is automatic; we
# also mark the lock fd non-inheritable as belt-and-suspenders. Running each round
# as a child of the loop in its OWN session is what makes timeout teardown, the
# cleanup-on-exit, and a SIGKILL-self-cleaning bubble behave like the shell.
# ============================================================================


class RoundContext:
    """Holds the per-worker round lock for the life of a round, runs cleanup on any exit, and routes
    SIGTERM→143 / SIGINT→130 through that cleanup (so a loop-sent SIGTERM still releases the lease)."""

    def __init__(self, cfg: Config, *, record_activity=True):
        self.cfg = cfg
        self._environ = dict(os.environ)  # Before the round adds to it; see `start_after_round`.
        self.deadline = float(os.environ.get("TAUCETI_ROUND_DEADLINE") or (time.time() + ROUND_TIMEOUT))
        os.environ["TAUCETI_ROUND_DEADLINE"] = str(self.deadline)
        self._fd: int | None = None
        self._cleanups: list = []
        self._done = False
        self.interrupted = False
        self.activity = None
        self.record_activity = record_activity

    def __enter__(self) -> RoundContext:
        self.cfg.state.mkdir(parents=True, exist_ok=True)
        path = self.cfg.state / "round.lock"
        # spawn_round sets this for a loop's rounds; a one-off round refuses at once. Popped so the
        # round's own children (an agent running `tauceti work`) do not inherit it.
        wait = float(os.environ.pop("TAUCETI_ROUND_LOCK_WAIT", "0") or 0)
        fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o644)
        os.set_inheritable(fd, False)
        if not lock_round(fd, wait, f"worker '{self.cfg.wid}' round.lock is held"):
            os.close(fd)
            message = f"another round for worker '{self.cfg.wid}' holds {path} — one round per worker at a time"
            if wait:
                # Not a failed round: the loop reselects shortly, without failure backoff.
                raise ClaimCollision(f"{message} (still held after {wait:.0f}s)")
            raise Die(message)
        self._fd = fd
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
        signal.signal(signal.SIGINT, lambda *_: sys.exit(130))
        atexit.register(self._cleanup)
        # Rounds are all-or-nothing; delete the continuation and recovery state older releases kept.
        # Holding round.lock, nothing of this worker can be using it.
        try:
            from .retention import fresh_report, purge_legacy

            purged = purge_legacy(self.cfg.state, fresh_report(), checkout=self.cfg.checkout)
            for error in purged["errors"]:
                log(f"retention: {error}")
            if purged["removed"]:
                log(f"retention: deleted legacy continuation and recovery state: {', '.join(purged['removed'])}")
        except Exception as error:
            log(f"retention: legacy state cleanup deferred: {error}")
        if self.record_activity:
            from .retention import recycle

            try:
                from .background_relink import LOOP_ROUND

                # A loop's round: its loop runs on and fetches the Lake store again. A one-shot
                # round holds no instance lock, so pressure may have chosen it for that store.
                result = recycle(self.cfg, live=os.environ.get(LOOP_ROUND) == "1")
                for error in result["errors"]:
                    log(f"retention: {error}")
                if result["removed"]:
                    log(f"retention: recycled {result.get('removed_count', len(result['removed']))} generated paths")
            except Exception as error:
                log(f"retention: cache recycling deferred: {error}")
            # Every run mode passes here (one-off rounds, --loop, Docker, managed workers), so the
            # collector reaches hosts without an installed service, at most hourly.
            try:
                from .retention import ROUND_REQUEST_SPACING, request_cleanup

                request_cleanup(fallback=True, spacing=ROUND_REQUEST_SPACING)
            except Exception as error:
                log(f"retention: cleanup request deferred: {error}")
        if self.record_activity:
            from .cache_storage import admit

            try:
                admit(self.cfg)
            except BaseException:
                self._cleanup()
                raise
            from .activity import Round

            self.activity = Round(self.cfg.wid)
        # Register first: LIFO cleanup records resources after claim/build teardown.
        try:
            from .resources import RoundResources

            monitor = RoundResources(self.cfg).start()
            self.add_cleanup(monitor.finish)
        except Exception as error:
            log(f"resources: could not start sampling ({type(error).__name__}: {error})")
        return self

    def add_cleanup(self, fn) -> None:
        self._cleanups.append(fn)

    def _cleanup(self) -> None:
        if self._done:
            return
        self._done = True
        if self.activity:
            self.activity.finish()
        for fn in reversed(self._cleanups):  # LIFO: stop heartbeat, pop bubble, release claim
            try:
                fn()
            except Exception as e:
                log(f"cleanup step failed: {e}")
        # Still under the round lock: forget the round's worktrees (removed only without persistence).
        from .round_worktrees import release

        release(self.cfg)
        if self._fd is not None:
            try:
                if self.record_activity:
                    try:
                        os.utime(self._fd, None)  # last use, without another lifecycle record
                    except OSError as error:
                        log(f"retention: could not record checkout use: {error}")
                fcntl.flock(self._fd, fcntl.LOCK_UN)
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        # Last: nothing of this round needs its build tree any more.
        from .background_relink import start_after_round

        try:
            start_after_round(self._environ)
        except Exception as e:
            log(f"canonical store: between-rounds relink not started: {e}")

    def __exit__(self, *exc) -> bool:
        self.interrupted = exc[0] in (SystemExit, KeyboardInterrupt)
        if self.activity:
            self.activity.finish(exc[1])
        self._cleanup()
        return False


def lock_round(fd: int, wait: float, what: str) -> bool:
    """Take an exclusive flock on `fd`, waiting up to `wait` seconds for its holder to let go.

    A loop's next round can find its worker's lock briefly held by another worker's round that is
    removing this worker's leftover worktree (round_worktrees.sweep), or by a round of a loop that was
    restarted while it ran. Waiting turns either into a short delay instead of a failed round."""
    deadline = time.monotonic() + wait
    waiting = False
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if waiting:
                log(f"{what}: acquired after waiting")
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            if not waiting:
                log(f"{what}: waiting up to {wait:.0f}s for its holder to release it")
                waiting = True
            time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))


def spawn_round(
    argv_tail: list[str], *, timeout: int = ROUND_TIMEOUT, halt_channel: int | None = None
) -> subprocess.Popen:
    """Spawn one round as a child in its OWN session (so the loop can kill the whole group). Invokes
    the current interpreter directly on this file (NOT via the uv shebang) to avoid a uv wrapper
    process between the loop and the round — sys.executable is already the uv-resolved interpreter.
    `halt_channel` is the write end of a pipe the round reports an identity halt on."""
    cmd = self_argv("_round", *argv_tail)
    env = self_env()
    env["TAUCETI_ROUND_DEADLINE"] = str(time.time() + timeout)
    env["TAUCETI_ROUND_LOCK_WAIT"] = str(ROUND_LOCK_WAIT)
    env["TAUCETI_LOOP_ROUND"] = "1"  # The loop starts the between-rounds relink after this round.
    env.pop(HALT_CHANNEL, None)
    passed = ()
    if halt_channel is not None:
        env[HALT_CHANNEL] = str(halt_channel)
        passed = (halt_channel,)
    return subprocess.Popen(cmd, start_new_session=True, env=env, pass_fds=passed)


def signal_group(pgid: int, sig: int) -> str:
    """Send `sig` to process group `pgid`. Returns "sent", "gone", or "denied"; never raises.

    "gone" is ESRCH: no such process group, so there is nothing to clean up.

    "denied" is EPERM: the group exists but killpg found no member it could signal. On Darwin that
    is what a group reports once its survivors are all zombies — XNU's killpg1 skips SZOMB members
    while iterating an explicit process group and then returns EPERM having signalled none — which
    is the state a just-killed leader is in until its parent wait()s it, and is why the round sweep
    blew up on macOS. It is NOT only that. A live member whose real or saved uid no longer matches
    ours (an agent running `sudo -u other`), a MAC policy denial, or the accepted pgid-reuse race
    landing on somebody else's group all report the same thing, and killpg cannot tell them apart.

    So "denied" must not be read as "clean". Callers stop, because a signal that could not be
    delivered will not be delivered by repeating it, but they say so rather than claiming success.
    """
    try:
        os.killpg(pgid, sig)
        return "sent"
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        return "denied"


def kill_round_group(p: subprocess.Popen, term_grace: int = 30) -> None:
    """SIGTERM the round's process group, give it term_grace to clean up, then SIGKILL — the
    `timeout --kill-after=30s` teardown, but reaching the whole group (agent + build daemons)."""
    try:
        pgid = os.getpgid(p.pid)
    except ProcessLookupError:
        return
    sent = signal_group(pgid, signal.SIGTERM)
    if sent == "gone":
        return
    if sent == "denied":
        # Nothing in the group can be signalled, so neither the grace wait nor SIGKILL will achieve
        # anything, and p.wait() below would block for as long as the leader happens to live.
        log(f"WARNING: round group {pgid} refused SIGTERM; leaving teardown to the operator")
        return
    try:
        p.wait(term_grace)
    except subprocess.TimeoutExpired:
        if signal_group(pgid, signal.SIGKILL) == "denied" and p.poll() is None:
            # The leader is still running and we could not signal its group. Nothing here can force
            # it down, and p.wait() below would block forever, so report and leave it to the operator.
            log(f"WARNING: round {p.pid} is still alive but its process group refused SIGKILL; not waiting")
            return
        p.wait()


def reap_round_group(pgid: int, term_grace: float = 2.0) -> None:
    """Sweep any processes still alive in a finished round's process group — the background poll-loops a
    tool-using agent leaves behind. Claude Code's Bash tool, waiting on a backgrounded `lake build`,
    synthesizes `until ... do sleep; done` (and, on a job-control quirk in non-interactive bash, a
    `until ! kill -0 %1; do :; done` that busy-spins a whole core). When the agent exits 0 those loops
    have no parent left and reparent to init, surviving forever. The round runs in its OWN session
    (spawn_round's start_new_session ⇒ the group id equals the leader pid), so signalling `pgid` reaches
    only the round's descendants — never the loop driver or the user's shell. Idempotent: a no-op when
    the group is already empty (the clean, common case) or already torn down by kill_round_group."""
    sent = signal_group(pgid, signal.SIGTERM)
    if sent == "gone":
        return  # group empty — round left nothing behind
    if sent == "denied":
        log(f"round group {pgid}: nothing signalable left to sweep (likely already-exited stragglers)")
        return
    deadline = time.monotonic() + term_grace
    while time.monotonic() < deadline:
        probe = signal_group(pgid, 0)
        if probe == "gone":
            return  # stragglers died on SIGTERM
        if probe == "denied":
            log(f"round group {pgid}: survivors are no longer signalable; leaving them")
            return
        time.sleep(0.05)
    if signal_group(pgid, signal.SIGKILL) == "denied":
        log(f"WARNING: round group {pgid} ignored SIGTERM and refused SIGKILL; stragglers may survive")


class Claims:
    """[COOP] branch claims + the [HARD] push-arbiter env. Mutating tasks take a branch/<pr> claim and
    heartbeat it (dedup only; git-safe-push's branch CAS is the real guarantee). The heartbeat is a
    detached child that dies with the parent via an inherited pipe (EOF when the parent goes, even on
    SIGKILL), never runs the round's cleanup, and never holds the round.lock fd (pass_fds keeps only
    the pipe; the lock fd is non-inheritable + closed by close_fds)."""

    def __init__(self, cfg: Config, ctx: RoundContext):
        self.cfg = cfg
        self.ctx = ctx
        self.held: tuple[str, str] | None = None
        self._hb: subprocess.Popen | None = None
        self._hb_wfd: int | None = None
        # Set when the heartbeat reports the lease lost; branch work passes it to the agent as its
        # cancellation event, so a lost claim cancels the owned agent process group.
        self.lost = threading.Event()
        self._stopped = threading.Event()
        self.collisions = 0
        self.lease_started: float | None = None
        self.strict_owner = ""

    def begin_branch_work(self, pr: int, head: str, refname: str, owner: str, repo: str, *, strict=False) -> bool:
        """Take the branch claim and set the push-arbiter env. Returns False if claimed elsewhere
        (caller skips this PR — dedup). A claim error raises GitHubUnavailable before any agent starts:
        the branch CAS would still stop a clobber, but not two paid agent runs on one PR, and an
        unreadable claim namespace is almost always GitHub itself being unreachable from this host.
        Once the namespace has been unreachable for the bounded wait (claim_outage), the work
        proceeds unclaimed instead, so a long outage cannot stop the worker.

        The claim goes to the worker's claim namespace, NOT to the PR's head repository: `branch/<pr>`
        is keyed on the canonical PR number, so two workers contend for it wherever they are, whereas a
        claim in someone else's fork is one only its owner can push. `owner`/`repo` still name the head
        repo, because that is where the push arbiter's branch CAS runs."""
        from . import bump_push

        bump_push.clear()
        try:
            # An automatic bump this account cannot push goes through the queue service's App.
            routed = bump_push.environment(pr, refname, owner, repo)
        except bump_push.Unavailable as error:
            log(f"branch #{pr}: {error} — skipping")
            return False
        key = f"branch/{pr}"
        claim_repo = claims_repo()
        claim_env = {**os.environ, "CLAIM_REPO": claim_repo}
        # Two hosts can have the same configured worker id. Give this attempt its own lease.
        self.strict_owner = "import-" + os.urandom(16).hex() if strict else ""
        if self.strict_owner:
            claim_env["TAUCETI_WORKER_ID"] = self.strict_owner
        self.lease_started = time.time()  # claim.sh dates the lease's expiry from no earlier than this
        try:
            rc = subprocess.run(
                [CLAIM_SH, "acquire", key, str(CLAIM_TTL_S)], capture_output=True, env=claim_env
            ).returncode
        except OSError:
            if not strict:
                raise
            rc = 2  # A missing helper must not consume a repair attempt.
        if rc == 0:
            claim_outage.reached(self.cfg.state)
        if rc == 1:
            self.collisions += 1
            log(f"branch #{pr} claimed by another worker — skipping (COOP dedup)")
            return False
        if rc != 0:
            os.environ.pop("TAUCETI_CLAIM_KEY", None)
            os.environ.pop("TAUCETI_CLAIM_REPO", None)
            if strict:
                log(f"branch #{pr}: no confirmed import repair lease — skipping")
                return False
            retry_at = claim_outage.defer_or_proceed(self.cfg.state, key, f"branch #{pr}", claim_repo)
            if retry_at is not None:
                raise GitHubUnavailable(f"branch #{pr}: claim namespace {claim_repo} unavailable", retry_at=retry_at)
        os.environ["TAUCETI_PUSH_REF"] = refname
        os.environ["TAUCETI_PUSH_EXPECT"] = head
        os.environ["TAUCETI_PUSH_REMOTE"] = f"https://github.com/{owner}/{repo}"
        os.environ.update(routed)
        os.environ["TAUCETI_CLAIM_SH"] = CLAIM_SH
        if rc != 0:
            return True  # Unclaimed after the bounded wait; the branch CAS still stops a clobber.
        self.held = (key, claim_repo)
        # The push arbiter keeps this branch lease namespace independently of an agent's target claim.
        os.environ["TAUCETI_CLAIM_REPO"] = claim_repo
        os.environ["TAUCETI_CLAIM_KEY"] = key
        self.ctx.add_cleanup(self.release)
        self.start_heartbeat(key, claim_repo)
        return True

    def holds_import_lease(self, pr: int) -> bool:
        if not self.strict_owner or not self.held or self.held[0] != f"branch/{pr}" or self.lost.is_set():
            return False
        key, repo = self.held
        env = {**os.environ, "CLAIM_REPO": repo, "TAUCETI_WORKER_ID": self.strict_owner}
        try:
            return subprocess.run([CLAIM_SH, "holds", key], capture_output=True, timeout=30, env=env).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def begin_target_work(self, area: str, slug: str) -> int:
        """Take the authoring claim `author/<area>/<slug>` before the agent launches, so workers that
        share a target list settle who writes what. Returns claim.sh's verdict: 0 held (heartbeat
        running, released with the round), 1 held by another worker, 2 the claim could not be
        registered. A claim still held from earlier in the round is released first. Cooperative only:
        it sets none of the push-arbiter env, and losing the lease mid-round is logged without
        stopping the agent."""
        if self.held:
            # A branch claim from a repair that fell through to authoring. Its renewer goes first,
            # so a failed release leaves the lease to expire rather than to a forgotten heartbeat.
            self.stop_heartbeat()
            self.release()
        key = f"author/{area}/{slug}"
        claim_repo = claims_repo()
        claim_env = {**os.environ, "CLAIM_REPO": claim_repo}
        self.lease_started = time.time()  # claim.sh dates the lease's expiry from no earlier than this
        rc = subprocess.run([CLAIM_SH, "acquire", key, str(CLAIM_TTL_S)], capture_output=True, env=claim_env).returncode
        if rc == 0:
            claim_outage.reached(self.cfg.state)
            self.held = (key, claim_repo)
            self.ctx.add_cleanup(self.release)
            try:
                self.start_heartbeat(key, claim_repo)
            except Exception:
                self.stop_heartbeat()
                self.release()
                raise
        return rc

    def start_heartbeat(self, key: str, claim_repo: str) -> None:
        rfd, wfd = os.pipe()
        os.set_inheritable(rfd, True)
        cmd = self_argv("_heartbeat", key, "--ppipe", str(rfd))
        env = self_env(
            {
                **os.environ,
                "CLAIM_REPO": claim_repo,
                "TAUCETI_CLAIM_SH": CLAIM_SH,
                "CLAIM_TTL": str(CLAIM_TTL_S),
                "CLAIM_LEASE_STARTED": repr(self.lease_started or time.time()),
            }
        )
        if self.strict_owner and key.startswith("branch/"):
            env["TAUCETI_WORKER_ID"] = self.strict_owner
        self._hb = subprocess.Popen(cmd, pass_fds=[rfd], env=env)
        os.close(rfd)  # parent keeps only the write end; its closure (or death) is the EOF signal
        self._hb_wfd = wfd
        self.ctx.add_cleanup(self.stop_heartbeat)
        # Each heartbeat has its own lost/stopped state, so one claim's loss never cancels the next.
        self.lost = lost = threading.Event()
        self._stopped = stopped = threading.Event()

        def watch(hb=self._hb):
            # Any other exit (a crash, a signal) also leaves the lease unrenewed until it expires.
            if hb.wait(None) != 0 and not stopped.is_set():
                branch = key.startswith("branch/")
                log(
                    f"claim {key}: lease lost; "
                    + ("cancelling the branch work that depends on it" if branch else "no longer renewing it")
                )
                lost.set()

        threading.Thread(target=watch, daemon=True).start()

    def stop_heartbeat(self) -> None:
        self._stopped.set()
        if self._hb_wfd is not None:
            try:
                os.close(self._hb_wfd)  # EOF → the heartbeat child exits on its own
            except OSError:
                pass
            self._hb_wfd = None
        if self._hb is not None:
            try:
                self._hb.terminate()
                self._hb.wait(5)
            except Exception:
                pass
            self._hb = None

    def release(self) -> None:
        if self.held:
            key, claim_repo = self.held
            env = {**os.environ, "CLAIM_REPO": claim_repo}
            if self.strict_owner and key.startswith("branch/"):
                env["TAUCETI_WORKER_ID"] = self.strict_owner
            try:
                subprocess.run([CLAIM_SH, "release", key], capture_output=True, env=env)
            except OSError:
                if not self.strict_owner or not key.startswith("branch/"):
                    raise
                log(f"claim {key}: release helper unavailable; leaving lease to expire")
            self.strict_owner = ""
            self.held = None
            os.environ.pop("TAUCETI_CLAIM_KEY", None)
            os.environ.pop("TAUCETI_CLAIM_REPO", None)
            from .bump_push import clear

            clear()


HEARTBEAT_LOST = 3
# claim.sh renew: 0 renewed, 1 lost (taken over or gone), anything else an error that says nothing
# about who holds the lease.
RENEW_LOST = 1
RENEW_ERROR_RETRY_S = 30
# A native forge's failed renewals back off exponentially from RENEW_ERROR_RETRY_S to this cap
# (decision 317, 4 Dec 2026: 60 to 210 failed Forgejo branch lease renewals per 10 minutes, each
# retried every 30 s against an already overloaded repository).
RENEW_ERROR_RETRY_CAP_S = 240


def renew_retry_interval(key: str, failures: int) -> float:
    """Seconds before retrying `key`'s renewal after `failures` consecutive failed ones.

    A Forgejo lease (claim.sh hands it to source_claims while a native source is bound; author leases
    stay on GitHub) doubles from RENEW_ERROR_RETRY_S per failure up to RENEW_ERROR_RETRY_CAP_S.
    GitHub leases keep the flat RENEW_ERROR_RETRY_S. Never longer than the regular heartbeat."""
    native = bool(os.environ.get("TAUCETI_SOURCE_BINDING")) and not key.startswith("author/")
    retry = RENEW_ERROR_RETRY_S
    if native:
        retry = min(RENEW_ERROR_RETRY_S * 2 ** max(failures - 1, 0), RENEW_ERROR_RETRY_CAP_S)
    return min(CLAIM_HEARTBEAT_S, retry)


RENEW_TIMEOUT_S = 60
# Give up this long before the last renewed lease expires: the slack covers a renewal's own
# duration and peers' clocks.
RENEW_EXPIRY_MARGIN_S = RENEW_TIMEOUT_S + 30


_renewal: subprocess.Popen | None = None  # the heartbeat's renewal in flight, killed with the heartbeat


def _kill_renewal() -> None:
    if _renewal is not None:
        try:
            os.killpg(_renewal.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _renew(key: str) -> int | None:
    """One `claim.sh renew`, bounded by RENEW_TIMEOUT_S; None when it could not finish. A renewal
    that times out is killed with its whole process group, so retries do not pile up Git children."""
    global _renewal
    # Hold SIGTERM until the child is recorded, so the handler can never miss a renewal it started.
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    try:
        _renewal = subprocess.Popen(
            [CLAIM_SH, "renew", key],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            # The child inherits the blocked mask; the renewal itself must stay terminable.
            preexec_fn=lambda: signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM}),
        )
    except OSError:
        return None
    finally:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
    try:
        return _renewal.wait(RENEW_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        _kill_renewal()
        _renewal.wait()
        return None
    finally:
        _renewal = None


def cmd_heartbeat(args) -> int:
    """Internal: renew a claim lease every CLAIM_HEARTBEAT_S until the parent dies (pipe EOF) or the
    lease is lost. Never runs the round's cleanup (default signal disposition, no RoundContext).

    Only a renewal that reports the lease taken or gone loses it at once. A renewal that errors (the
    forge or its Git transport briefly unavailable, or a renewal that times out) is retried sooner,
    because the lease renewed last is still ours until it expires: after 30 s on GitHub, and on a
    native forge after 30 s, 60 s, 120 s and then every 240 s (renew_retry_interval). The heartbeat
    gives up while a margin of that lease remains, so no renewal attempt can outlast it. Times are wall-clock, the
    clock claim.sh dates `expires_at` by; a renewal's expiry is dated from no earlier than when it
    was started."""
    import select

    def terminated(_signum, _frame):
        # stop_heartbeat terminates this process; its renewal runs in its own session and goes too.
        _kill_renewal()
        os._exit(0)

    signal.signal(signal.SIGTERM, terminated)
    key = args.key
    ppipe = args.ppipe
    ttl = int(os.environ.get("CLAIM_TTL") or CLAIM_TTL_S)
    try:
        renewed = float(os.environ["CLAIM_LEASE_STARTED"])
    except (KeyError, ValueError):
        renewed = time.time()
    interval = CLAIM_HEARTBEAT_S
    failures = 0
    while True:
        if time.time() + interval + RENEW_EXPIRY_MARGIN_S >= renewed + ttl:
            interval = max(0, renewed + ttl - RENEW_EXPIRY_MARGIN_S - time.time())
        if ppipe is not None:
            r, _, _ = select.select([ppipe], [], [], interval)
            if r:  # readable ⇒ EOF (we never write to the pipe) ⇒ parent gone
                try:
                    if os.read(ppipe, 1) == b"":
                        return 0
                except OSError:
                    return 0
        else:
            time.sleep(interval)
        attempted = time.time()
        if attempted + RENEW_EXPIRY_MARGIN_S >= renewed + ttl:
            return HEARTBEAT_LOST  # no renewal can finish inside the lease that is still ours
        rc = _renew(key)
        if rc == 0:
            renewed, interval, failures = attempted, CLAIM_HEARTBEAT_S, 0
            continue
        if rc == RENEW_LOST:
            return HEARTBEAT_LOST  # stop renewing so it can expire, and tell the round
        failures += 1
        interval = renew_retry_interval(key, failures)
        log(f"claim {key}: renewal unavailable (rc={rc}); retrying in {interval}s")


def run_round_subprocess(argv_tail: list[str], timeout: int = ROUND_TIMEOUT) -> int:
    """Run one round as a child under a hard timeout; tear down the group on expiry. Used by the loop.
    Maps a timed-out round to rc 124, a SIGKILL-after-grace to 137 (matching the shell's `timeout`).

    A round that exits EX_HALTED having reported an identity halt raises that `Halted` here, whether
    or not it could write the halt record; a status 84 from anything else is returned as it is."""
    from .budget import budget_dir, process_identity
    from .claude_api import api_mode
    from .usage_supervisor import ensure_supervisor, record_round_end

    accounting = api_mode()
    if accounting:
        try:
            ensure_supervisor(budget_dir())
        except Exception as error:
            log(f"usage supervisor startup pending: {error}")
    verdicts, channel = os.pipe()
    try:
        p = spawn_round(argv_tail, timeout=timeout, halt_channel=channel)
    except BaseException:
        os.close(verdicts)
        raise
    finally:
        os.close(channel)
    owner = process_identity(p.pid) if accounting else None
    ending = "exit"
    pgid = p.pid  # spawn_round's start_new_session ⇒ the round leads its own group; pgid == leader pid
    try:
        rc = p.wait(timeout)
        if rc == EX_HALTED and (halt := receive_halt(verdicts)) is not None:
            raise halt
        return rc
    except subprocess.TimeoutExpired:
        ending = "timeout"
        log(f"round timed out after {timeout}s — tearing down")
        kill_round_group(p)
        rc = p.returncode
        return 137 if rc is not None and rc < 0 and -rc == signal.SIGKILL else 124
    except KeyboardInterrupt:
        ending = "signal"
        kill_round_group(p)
        raise
    finally:
        os.close(verdicts)
        # Even a round that exits 0 can leave the agent's backgrounded build-waiters alive; the timeout
        # path's kill_round_group never runs for it. Sweep the group on EVERY exit so a leaked poll-loop
        # lives at most one round, not forever (a no-op once kill_round_group already cleared the group).
        # Unlike kill_round_group (which signals while the leader PID is still live), p.wait() has already
        # reaped the leader here, so the group is held open only by stragglers. The lone wrong-kill window
        # — the freed leader PID being reused AND the reuser making itself a group leader before this line
        # — is microseconds wide and needs a deliberate setsid; we accept it. Host agents and
        # supervised tools also sweep their own groups, including in one-shot rounds.
        reap_round_group(pgid)
        if accounting:
            try:
                record_round_end(
                    budget_dir(),
                    owner,
                    "signal" if ending == "exit" and p.returncode is not None and p.returncode < 0 else ending,
                    p.returncode,
                )
                ensure_supervisor(budget_dir())
            except Exception as error:
                log(f"usage supervisor recovery pending: {error}")
