#!/usr/bin/env python3
"""Maintenance branch claims live in the worker's claim namespace, not in the PR's head repository.

`branch/<pr>` is keyed on the canonical PR number, so every worker contending for that PR must write
to the SAME place for the claim to mean anything; a claim in the head repository is one only its owner
can push. The push arbiter is unaffected and still targets the head repo (that CAS, not the claim, is
the hard guard). The claim remains cooperative, but a claim error defers the work rather than
running a paid agent unclaimed. These tests stub only process execution
and the namespace resolver, so they can pin repository selection without touching GitHub.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from tauceti_worker import claim_outage  # noqa: E402
from tauceti_worker import github as gh_mod  # noqa: E402
from tauceti_worker import round as round_mod  # noqa: E402

CLAIMS = "TauCetiProject/tauceti-claims"


class FakeContext:
    def __init__(self):
        self.cleanups = []

    def add_cleanup(self, fn):
        self.cleanups.append(fn)


class Harness:
    def __init__(self, acquire_results, override=None, resolved=CLAIMS):
        self.acquire_results = iter(acquire_results)
        self.acquired_from = []
        self.released_from = []
        self.heartbeats = []
        self.saved_env = os.environ.copy()
        self.real_run = round_mod.subprocess.run
        self.real_heartbeat = round_mod.Claims.start_heartbeat
        self.real_resolve = gh_mod._resolve_claims_repo

        for key in (
            "CLAIM_REPO",
            "TAUCETI_CLAIM_KEY",
            "TAUCETI_CLAIM_REPO",
            "TAUCETI_CLAIM_SH",
            "TAUCETI_PUSH_EXPECT",
            "TAUCETI_PUSH_REF",
            "TAUCETI_PUSH_REMOTE",
        ):
            os.environ.pop(key, None)
        if override is not None:
            os.environ["CLAIM_REPO"] = override

        # The real claims_repo() runs, so the override path is exercised for real; only the (networked)
        # shared-or-fork resolution behind it is stubbed.
        gh_mod._resolve_claims_repo = lambda: resolved

        def fake_run(cmd, *, capture_output=False, env=None, **_kwargs):
            assert capture_output
            claim_repo = env["CLAIM_REPO"]
            if cmd[1] == "acquire":
                self.acquired_from.append(claim_repo)
                return SimpleNamespace(returncode=next(self.acquire_results))
            if cmd[1] == "release":
                self.released_from.append(claim_repo)
                return SimpleNamespace(returncode=0)
            raise AssertionError(f"unexpected claim command: {cmd}")

        def fake_heartbeat(_claims, key, claim_repo):
            self.heartbeats.append((key, claim_repo))

        round_mod.subprocess.run = fake_run
        round_mod.Claims.start_heartbeat = fake_heartbeat
        self.state = Path(tempfile.mkdtemp())
        self.claims = round_mod.Claims(SimpleNamespace(state=self.state), FakeContext())

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self):
        round_mod.subprocess.run = self.real_run
        round_mod.Claims.start_heartbeat = self.real_heartbeat
        gh_mod._resolve_claims_repo = self.real_resolve
        os.environ.clear()
        os.environ.update(self.saved_env)


def check(name, fn):
    try:
        fn()
        print(f"[OK ] {name}")
        return 0
    except Exception as exc:
        print(f"[BAD] {name}: {exc}")
        return 1


def shared_namespace_lifecycle():
    with Harness([0]) as h:
        assert h.claims.begin_branch_work(143, "abc", "feature", "alice", "TauCeti")
        assert h.acquired_from == [CLAIMS]
        assert h.heartbeats == [("branch/143", CLAIMS)]
        assert "CLAIM_REPO" not in os.environ
        assert os.environ["TAUCETI_CLAIM_REPO"] == CLAIMS
        # The arbiter still pushes to the head repository; only the claim moved.
        assert os.environ["TAUCETI_PUSH_REMOTE"] == "https://github.com/alice/TauCeti"
        h.claims.release()
        assert h.released_from == [CLAIMS]
        assert "TAUCETI_CLAIM_KEY" not in os.environ
        assert "TAUCETI_CLAIM_REPO" not in os.environ


def fork_namespace_lifecycle():
    with Harness([0], resolved="alice/TauCeti") as h:
        # An operator with no shared access claims in their own fork, for any PR, including one whose
        # head lives somewhere they could never push.
        assert h.claims.begin_branch_work(91, "abc", "feature", "bob", "TauCeti")
        assert h.acquired_from == ["alice/TauCeti"]
        assert h.heartbeats == [("branch/91", "alice/TauCeti")]
        assert os.environ["TAUCETI_PUSH_REMOTE"] == "https://github.com/bob/TauCeti"
        h.claims.release()
        assert h.released_from == ["alice/TauCeti"]


def head_repository_is_never_the_claim_repository():
    with Harness([0]) as h:
        assert h.claims.begin_branch_work(7, "abc", "feature", "TauCetiProject", "TauCeti")
        # Canonical is never chosen, not even when the PR head is on it: nobody outside the org can
        # push there, and a claim repo you cannot push to errors on every acquire.
        assert h.acquired_from == [CLAIMS]


def explicit_override():
    with Harness([0], override="coordination/claims") as h:
        assert h.claims.begin_branch_work(143, "abc", "feature", "alice", "TauCeti")
        assert h.acquired_from == ["coordination/claims"]
        assert h.heartbeats == [("branch/143", "coordination/claims")]
        assert os.environ["TAUCETI_CLAIM_REPO"] == "coordination/claims"
        h.claims.release()
        assert h.released_from == ["coordination/claims"]
        assert os.environ["CLAIM_REPO"] == "coordination/claims"


def skipped_candidate_does_not_leak():
    with Harness([1, 0]) as h:
        assert not h.claims.begin_branch_work(1, "a", "one", "alice", "TauCeti")
        assert "TAUCETI_CLAIM_KEY" not in os.environ
        assert "TAUCETI_CLAIM_REPO" not in os.environ
        assert h.claims.begin_branch_work(2, "b", "two", "bob", "TauCeti")
        assert h.acquired_from == [CLAIMS, CLAIMS]
        assert h.heartbeats == [("branch/2", CLAIMS)]
        assert os.environ["TAUCETI_PUSH_REMOTE"] == "https://github.com/bob/TauCeti"
        h.claims.release()
        assert h.released_from == [CLAIMS]


def acquire_error_defers_before_any_agent():
    with Harness([2]) as h:
        try:
            h.claims.begin_branch_work(143, "abc", "feature", "alice", "TauCeti")
        except round_mod.GitHubUnavailable as error:
            assert error.retry_at and error.retry_at > time.time()
        else:
            raise AssertionError("a claim error must defer the PR, not run its agent unclaimed")
        assert h.acquired_from == [CLAIMS]
        assert h.heartbeats == []
        assert h.claims.held is None
        # Nothing is armed for a push that will not happen.
        for key in ("TAUCETI_CLAIM_KEY", "TAUCETI_CLAIM_REPO", "TAUCETI_PUSH_EXPECT", "TAUCETI_PUSH_REF"):
            assert key not in os.environ, key


def unreadable_namespace_is_an_error_not_an_absent_claim():
    """An origin that cannot be listed (GitHub unreachable or refusing) is exit 2 for acquire and
    renew. Read as "no ref", acquire would push a create the outage then rejects, and renew would
    report a live lease lost and cancel its agent."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": f"url.{root / 'missing.git'}.insteadOf",
            "GIT_CONFIG_VALUE_0": "https://github.com/fixture/claims",
            "GIT_CONFIG_KEY_1": "protocol.file.allow",
            "GIT_CONFIG_VALUE_1": "always",
            "CLAIM_REPO": "fixture/claims",
            "TAUCETI_WORKER_ID": "only",
            "CLAIM_GITDIR": str(root / "scratch.git"),
        }
        for verb in ("acquire", "renew"):
            result = subprocess.run(
                [REPO / "scripts/claim.sh", verb, "branch/123", "1500"],
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            assert result.returncode == 2, (verb, result.returncode, result.stderr)
            assert "unexpected push error" not in result.stderr, (verb, result.stderr)


def list_claims_with_explicit_bare_repository():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        remote = root / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", remote], check=True)
        env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CONFIG_COUNT": "3",
            "GIT_CONFIG_KEY_0": f"url.{remote}.insteadOf",
            "GIT_CONFIG_VALUE_0": "https://github.com/fixture/claims",
            "GIT_CONFIG_KEY_1": "protocol.file.allow",
            "GIT_CONFIG_VALUE_1": "always",
            "GIT_CONFIG_KEY_2": "safe.bareRepository",
            "GIT_CONFIG_VALUE_2": "explicit",
            "CLAIM_REPO": "fixture/claims",
            "CLAIM_GITDIR": str(root / "scratch.git"),
            "TAUCETI_WORKER_ID": "fixture-worker",
        }
        env.pop("TAUCETI_SOURCE_BINDING", None)

        def claim(*args):
            return subprocess.run(
                [REPO / "scripts/claim.sh", *args], env=env, capture_output=True, text=True, timeout=20
            )

        result = claim("list")
        assert result.returncode == 0 and result.stdout == "", (result.returncode, result.stderr)
        result = claim("acquire", "author/fixture/one", "1500")
        assert result.returncode == 0, (result.returncode, result.stderr)
        result = claim("list", "author")
        assert result.returncode == 0 and result.stdout.startswith("author/fixture/one\t"), result
        assert claim("list", "nothing").stdout == ""


def relative_remote_is_resolved_from_the_scratch_repository():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        remote = root / "claims" / "remote.git"
        caller = root / "elsewhere" / "work"
        caller.mkdir(parents=True)
        # What `../remote.git` would name from the caller's directory.
        wrong = root / "elsewhere" / "remote.git"
        for path in (remote, wrong):
            subprocess.run(["git", "init", "-q", "--bare", path], check=True)
        env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CONFIG_COUNT": "3",
            "GIT_CONFIG_KEY_0": "url.../remote.git.insteadOf",
            "GIT_CONFIG_VALUE_0": "https://github.com/fixture/claims",
            "GIT_CONFIG_KEY_1": "protocol.file.allow",
            "GIT_CONFIG_VALUE_1": "always",
            "GIT_CONFIG_KEY_2": "safe.bareRepository",
            "GIT_CONFIG_VALUE_2": "explicit",
            "CLAIM_REPO": "fixture/claims",
            "CLAIM_GITDIR": str(root / "claims" / "scratch.git"),
            "TAUCETI_WORKER_ID": "fixture-worker",
        }
        env.pop("TAUCETI_SOURCE_BINDING", None)

        def refs(path):
            command = ["git", "--git-dir", path, "for-each-ref", "--format=%(refname)"]
            return subprocess.run(command, check=True, capture_output=True, text=True).stdout.split()

        for verb, expected in (("acquire", ["refs/tauceti-claims/author/fixture/one"]), ("release", [])):
            result = subprocess.run(
                [REPO / "scripts/claim.sh", verb, "author/fixture/one"],
                env=env,
                cwd=caller,
                capture_output=True,
                text=True,
                timeout=20,
            )
            assert result.returncode == 0, (verb, result.returncode, result.stderr)
            assert refs(remote) == expected, (verb, refs(remote))
            assert refs(wrong) == [], (verb, refs(wrong))


def simultaneous_claim_creates_select_one_worker():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        remote, barrier = root / "remote.git", root / "barrier"
        subprocess.run(["git", "init", "-q", "--bare", remote], check=True)
        barrier.mkdir()
        hook = remote / "hooks/pre-receive"
        # Both receive processes advertise the absent ref before either can
        # create it, reproducing Git's "reference already exists" rejection.
        hook.write_text(
            "#!/usr/bin/env python3\nimport os,pathlib,time,sys\n"
            "p=pathlib.Path(os.environ['RACE_BARRIER']);(p/str(os.getpid())).touch()\n"
            "until=time.monotonic()+10\n"
            "while len(list(p.iterdir()))<2:\n"
            " if time.monotonic()>until:sys.exit(1)\n"
            " time.sleep(.01)\n"
        )
        hook.chmod(0o755)
        env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": f"url.{remote}.insteadOf",
            "GIT_CONFIG_VALUE_0": "https://github.com/fixture/claims",
            "GIT_CONFIG_KEY_1": "protocol.file.allow",
            "GIT_CONFIG_VALUE_1": "always",
            "RACE_BARRIER": str(barrier),
            "CLAIM_REPO": "fixture/claims",
        }

        def acquire(worker, key="branch/123"):
            return subprocess.run(
                [REPO / "scripts/claim.sh", "acquire", key, "1500"],
                env={**env, "TAUCETI_WORKER_ID": worker, "CLAIM_GITDIR": str(root / f"{worker}.git")},
                capture_output=True,
                text=True,
                timeout=20,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(acquire, ("first", "second")))
        assert sorted(result.returncode for result in results) == [0, 1], [
            (result.returncode, result.stderr) for result in results
        ]
        # A rejected write without a live peer is still an infrastructure error,
        # which the worker defers on rather than treating as contention.
        hook.write_text("#!/bin/sh\nexit 1\n")
        rejected = acquire("third", "branch/456")
        assert rejected.returncode == 2, rejected.stderr


def acquire_from_shared_scratch(root, after, then):
    """Acquire branch/123 through the scratch repository root/scratch.git, which another worker is
    writing. `sleep` only counts, and the call number `after` runs `then`: what the other one does
    meanwhile. Returns the result, the number of sleeps, and the leases at each remote."""
    sleeps, shim = root / "sleeps", root / "bin"
    remotes = {name: root / f"{name}.git" for name in ("claims", "previous")}
    for remote in remotes.values():
        subprocess.run(["git", "init", "-q", "--bare", remote], check=True)
    shim.mkdir()
    sleep = shim / "sleep"
    sleep.write_text(f'#!/bin/sh\necho >>"{sleeps}"\n[ "$(wc -l <"{sleeps}")" -ne {after} ] || {then}\n')
    sleep.chmod(0o755)
    settings = [(f"url.{remote}.insteadOf", f"https://github.com/fixture/{name}") for name, remote in remotes.items()]
    settings.append(("protocol.file.allow", "always"))
    env = {
        **os.environ,
        "PATH": f"{shim}{os.pathsep}{os.environ['PATH']}",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_COUNT": str(len(settings)),
        **{f"GIT_CONFIG_KEY_{i}": key for i, (key, _) in enumerate(settings)},
        **{f"GIT_CONFIG_VALUE_{i}": value for i, (_, value) in enumerate(settings)},
        "CLAIM_REPO": "fixture/claims",
        "TAUCETI_WORKER_ID": "second",
        "CLAIM_GITDIR": str(root / "scratch.git"),
    }
    result = subprocess.run(
        [REPO / "scripts/claim.sh", "acquire", "branch/123", "1500"],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    leases = {
        name: subprocess.run(
            ["git", "-C", remote, "for-each-ref", "--format=%(refname)"], capture_output=True, text=True, check=True
        ).stdout.split()
        for name, remote in remotes.items()
    }
    return result, len(sleeps.read_text().splitlines()) if sleeps.exists() else 0, leases


def a_half_made_scratch_repository_is_waited_for():
    """Workers on one host share claim.sh's scratch repository, and one may find its directory before
    another's `git init` has filled it. It looks ten times, `sleep`ing in between, before it fails. It
    never takes a repository around that directory for the scratch repository."""
    for made_after, expected in ((3, (0, 3)), (0, (2, 10))):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scratch, around = root / "scratch.git", "https://github.com/fixture/around"
            subprocess.run(["git", "init", "-q", root], check=True)
            subprocess.run(["git", "-C", root, "remote", "add", "origin", around], check=True)
            scratch.mkdir()
            result, slept, _ = acquire_from_shared_scratch(root, made_after, f'exec git init -q --bare "{scratch}"')
            assert (result.returncode, slept) == expected, (made_after, result.returncode, slept, result.stderr)
            origin = subprocess.run(
                ["git", "-C", root, "config", "remote.origin.url"], capture_output=True, text=True, check=True
            )
            assert origin.stdout.strip() == around, origin.stdout


def a_locked_scratch_repository_never_sends_a_claim_to_its_previous_origin():
    """Another writer can hold the scratch repository's config lock. A claim then waits to correct an
    origin that names another repository, and fails if it cannot: its peers would not see a lease
    there. An origin that is already right needs no write."""
    for origin, freed_after, expected, leases in (
        ("previous", 0, (2, 10), {"claims": [], "previous": []}),
        ("previous", 3, (0, 3), {"claims": ["refs/tauceti-claims/branch/123"], "previous": []}),
        ("claims", 0, (0, 0), {"claims": ["refs/tauceti-claims/branch/123"], "previous": []}),
    ):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scratch = root / "scratch.git"
            subprocess.run(["git", "init", "-q", "--bare", scratch], check=True)
            url = f"https://github.com/fixture/{origin}"
            subprocess.run(["git", "-C", scratch, "remote", "add", "origin", url], check=True)
            lock = scratch / "config.lock"
            lock.touch()
            result, slept, found = acquire_from_shared_scratch(root, freed_after, f'rm "{lock}"')
            case = (origin, freed_after, result.returncode, slept, found, result.stderr)
            assert (result.returncode, slept) == expected, case
            assert found == leases, case


def heartbeat_child_uses_selected_repo():
    captured = {}
    real_popen = round_mod.subprocess.Popen

    class FakeProcess:
        def terminate(self):
            pass

        def wait(self, _timeout):
            return 0

    def fake_popen(cmd, *, pass_fds, env):
        captured.update(cmd=cmd, pass_fds=pass_fds, env=env)
        return FakeProcess()

    round_mod.subprocess.Popen = fake_popen
    claims = round_mod.Claims(SimpleNamespace(), FakeContext())
    try:
        claims.start_heartbeat("branch/143", CLAIMS)
        assert captured["env"]["CLAIM_REPO"] == CLAIMS
        assert captured["env"]["TAUCETI_CLAIM_SH"] == round_mod.CLAIM_SH
    finally:
        claims.stop_heartbeat()
        round_mod.subprocess.Popen = real_popen


def safe_push_scopes_claim_repo():
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        claim_log = tmp / "claim.log"
        claim = tmp / "claim.sh"
        claim.write_text('#!/bin/sh\nprintf "%s|%s\\n" "$CLAIM_REPO" "$1" >> "$CLAIM_LOG"\nexit 0\n')
        claim.chmod(0o755)
        git = tmp / "git"
        git.write_text(
            # mktag drains its input like the real one: git-safe-push runs under pipefail, so a fake
            # that exits before printf has written would fail the push with SIGPIPE at random.
            '#!/bin/sh\ncase "$*" in *mktag*) cat >/dev/null; echo aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa ;;\n'
            "*rev-parse*) echo aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa ;; esac\nexit 0\n"
        )
        git.chmod(0o755)
        env = {
            **os.environ,
            "PATH": f"{tmp}:{os.environ['PATH']}",
            "CLAIM_LOG": str(claim_log),
            "CLAIM_REPO": "coordination/global",
            "TAUCETI_CLAIM_KEY": "branch/143",
            "TAUCETI_CLAIM_REPO": CLAIMS,
            "TAUCETI_CLAIM_SH": str(claim),
            "TAUCETI_PUSH_REF": "feature",
            "TAUCETI_PUSH_EXPECT": "abc",
            "TAUCETI_PUSH_REMOTE": "https://github.com/alice/TauCeti",
        }
        result = subprocess.run([REPO / "scripts" / "git-safe-push"], env=env, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        assert claim_log.read_text().splitlines() == [f"{CLAIMS}|holds"]


def wrappers_check_the_claim_as_its_owner():
    """Overlap-fix leases are owned by a per-round token, not the worker id (ref-520, 22 Dec 2026).

    The round exports it as TAUCETI_CLAIM_OWNER and leaves TAUCETI_WORKER_ID the worker's, which the
    shared Mathlib allowlist is keyed on; the wrappers hand the token to claim.sh as its owner."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        claim_log = tmp / "claim.log"
        claim = tmp / "claim.sh"
        claim.write_text('#!/bin/sh\nprintf "%s|%s\\n" "$TAUCETI_WORKER_ID" "$1" >> "$CLAIM_LOG"\nexit 0\n')
        claim.chmod(0o755)
        git = tmp / "git"
        git.write_text(
            '#!/bin/sh\ncase "$*" in *mktag*) cat >/dev/null; echo aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa ;;\n'
            "*rev-parse*) echo aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa ;; esac\nexit 0\n"
        )
        git.chmod(0o755)
        gh = tmp / "gh"
        gh.write_text("#!/bin/sh\nexit 0\n")
        gh.chmod(0o755)
        base = {
            **os.environ,
            "PATH": f"{tmp}:{os.environ['PATH']}",
            "CLAIM_LOG": str(claim_log),
            "TAUCETI_WORKER_ID": "worker1",
            "TAUCETI_CLAIM_KEY": "overlap-fix/123",
            "TAUCETI_AUTHOR_CLAIM_KEY": "overlap-fix/123",
            "TAUCETI_CLAIM_SH": str(claim),
            "TAUCETI_PUSH_REF": "feature",
            "TAUCETI_PUSH_REMOTE": "https://github.com/alice/TauCeti",
        }
        for extra, owner in (({"TAUCETI_CLAIM_OWNER": "alice/worker1/run"}, "alice/worker1/run"), ({}, "worker1")):
            claim_log.write_text("")
            env = {**base, **extra}
            pushed = subprocess.run([REPO / "scripts" / "git-safe-push"], env=env, capture_output=True, text=True)
            assert pushed.returncode == 0, pushed.stderr
            created = subprocess.run(
                [REPO / "scripts" / "gh-safe-pr-create", "--body", "b"], env=env, capture_output=True, text=True
            )
            assert created.returncode == 0, created.stderr
            assert claim_log.read_text().splitlines() == [f"{owner}|holds", f"{owner}|holds"], claim_log.read_text()


def run_heartbeat(renewals, ttl=1500, durations=None, started=None, key="branch/143", native=False):
    """Drive cmd_heartbeat with a fake wall clock: each sleep advances it, each renewal returns the
    next code after taking its duration. `native` binds a Forgejo source, as a native round does.
    Returns (exit code, renewal start times)."""
    clock = [1000.0]
    attempts = []
    codes = iter(renewals)
    spans = iter(durations or [])
    real = (round_mod._renew, round_mod.time.sleep, round_mod.time.time, round_mod.log)

    def fake_renew(renewed_key):
        assert renewed_key == key
        attempts.append(clock[0] - 1000)
        code = next(codes)
        clock[0] += next(spans, 0)
        return None if code == "timeout" else code

    def fake_sleep(seconds):
        assert seconds >= 0
        clock[0] += seconds

    real_sigterm = round_mod.signal.getsignal(round_mod.signal.SIGTERM)
    round_mod._renew = fake_renew
    round_mod.time.sleep = fake_sleep
    round_mod.time.time = lambda: clock[0]
    round_mod.log = lambda _message: None
    saved = {k: os.environ.get(k) for k in ("CLAIM_TTL", "CLAIM_LEASE_STARTED", "TAUCETI_SOURCE_BINDING")}
    os.environ.pop("TAUCETI_SOURCE_BINDING", None)
    if native:
        os.environ["TAUCETI_SOURCE_BINDING"] = '{"forge": "https://git.example.org"}'
    os.environ["CLAIM_TTL"] = str(ttl)
    os.environ["CLAIM_LEASE_STARTED"] = repr(1000.0 if started is None else 1000.0 + started)
    try:
        rc = round_mod.cmd_heartbeat(SimpleNamespace(key=key, ppipe=None))
    finally:
        round_mod._renew, round_mod.time.sleep, round_mod.time.time, round_mod.log = real
        round_mod.signal.signal(round_mod.signal.SIGTERM, real_sigterm)
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return rc, attempts


def heartbeat_lost_lease_cancels_at_once():
    rc, attempts = run_heartbeat([0, 1])
    assert rc == round_mod.HEARTBEAT_LOST
    assert attempts == [300, 600], attempts


def heartbeat_retries_a_renewal_error_while_the_lease_lasts():
    # Two failed renewals (a forge outage) followed by a success keep the lease and the round.
    rc, attempts = run_heartbeat([2, "timeout", 0, 1])
    assert rc == round_mod.HEARTBEAT_LOST
    assert attempts == [300, 330, 360, 660], attempts


def heartbeat_backs_off_failed_forgejo_renewals():
    # Decision 317: a native forge's failed renewals wait 30, 60, 120 and then 240 s; a success
    # returns to the regular heartbeat and restarts the back-off.
    rc, attempts = run_heartbeat([2, 2, "timeout", 2, 2, 0, 2, 0, 1], native=True)
    assert rc == round_mod.HEARTBEAT_LOST
    assert attempts == [300, 330, 390, 510, 750, 990, 1290, 1320, 1620], attempts


def heartbeat_keeps_github_renewal_retries_flat():
    # GitHub leases, including an author lease taken during a native round, retry every 30 s.
    rc, attempts = run_heartbeat([2, 2, 2, 0, 1])
    assert rc == round_mod.HEARTBEAT_LOST
    assert attempts == [300, 330, 360, 390, 690], attempts
    rc, attempts = run_heartbeat([2, 2, 2, 0, 1], key="author/Algebra/a", native=True)
    assert attempts == [300, 330, 360, 390, 690], attempts


def renew_retry_interval_doubles_to_its_cap_on_forgejo_only():
    saved = os.environ.get("TAUCETI_SOURCE_BINDING")
    try:
        os.environ["TAUCETI_SOURCE_BINDING"] = "{}"
        assert [round_mod.renew_retry_interval("branch/1", n) for n in range(1, 7)] == [30, 60, 120, 240, 240, 240]
        assert round_mod.renew_retry_interval("author/a/b", 5) == round_mod.RENEW_ERROR_RETRY_S
        os.environ.pop("TAUCETI_SOURCE_BINDING")
        assert round_mod.renew_retry_interval("branch/1", 5) == round_mod.RENEW_ERROR_RETRY_S
    finally:
        if saved is None:
            os.environ.pop("TAUCETI_SOURCE_BINDING", None)
        else:
            os.environ["TAUCETI_SOURCE_BINDING"] = saved


def heartbeat_gives_up_before_an_unrenewed_lease_can_expire():
    # The last good renewal began at 0, so the lease ends by 1500; no attempt may run past it,
    # however long each one takes.
    rc, attempts = run_heartbeat([2] * 100, durations=[round_mod.RENEW_TIMEOUT_S] * 100)
    assert rc == round_mod.HEARTBEAT_LOST
    assert attempts[0] == 300, attempts
    assert attempts[-1] + round_mod.RENEW_TIMEOUT_S < 1500, attempts


def heartbeat_dates_the_lease_from_its_acquisition():
    # An acquisition that started 400s before the heartbeat leaves only that much less lease.
    rc, attempts = run_heartbeat([2] * 100, started=-400)
    assert rc == round_mod.HEARTBEAT_LOST
    assert attempts and attempts[-1] + round_mod.RENEW_TIMEOUT_S < 1100, attempts


def renewal_timeout_kills_its_process_group():
    with tempfile.TemporaryDirectory() as tmp:
        marker = Path(tmp) / "child.pid"
        script = Path(tmp) / "claim.sh"
        script.write_text(f"#!/bin/sh\nsleep 30 &\necho $! > {marker}\nwait\n")
        script.chmod(0o755)
        real = (round_mod.CLAIM_SH, round_mod.RENEW_TIMEOUT_S)
        round_mod.CLAIM_SH, round_mod.RENEW_TIMEOUT_S = str(script), 1
        try:
            assert round_mod._renew("branch/143") is None
        finally:
            round_mod.CLAIM_SH, round_mod.RENEW_TIMEOUT_S = real
        child = int(marker.read_text())
        for _ in range(50):
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            raise AssertionError("the renewal's child outlived its timeout")


def terminated_heartbeat_kills_its_renewal():
    with tempfile.TemporaryDirectory() as tmp:
        marker = Path(tmp) / "child.pid"
        script = Path(tmp) / "claim.sh"
        script.write_text(f"#!/bin/sh\nsleep 30 &\necho $! > {marker}\nwait\n")
        script.chmod(0o755)
        code = (
            "import sys, types; sys.path.insert(0, sys.argv[1]); from tauceti_worker import round as r; "
            "r.CLAIM_SH = sys.argv[2]; r.CLAIM_HEARTBEAT_S = 0; "
            "r.cmd_heartbeat(types.SimpleNamespace(key='branch/143', ppipe=None))"
        )
        hb = subprocess.Popen([sys.executable, "-c", code, str(REPO), str(script)])
        try:
            for _ in range(100):
                if marker.exists() and marker.read_text().strip():
                    break
                time.sleep(0.1)
            else:
                raise AssertionError("the renewal never started")
            hb.terminate()
            assert hb.wait(10) == 0
        finally:
            hb.kill()
        child = int(marker.read_text())
        for _ in range(50):
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            raise AssertionError("the renewal's child outlived the heartbeat")


def source_claim_setup_failure_is_unavailable_not_lost():
    from tauceti_tools.forge import ForgeError

    from tauceti_worker import source_claims

    real = source_claims._main

    def failing():
        raise ForgeError("Forgejo GET returned HTTP 502", status=502)

    source_claims._main = failing
    try:
        assert source_claims.main() == 2
    finally:
        source_claims._main = real


class FakeClock:
    """claim_outage's wall clock, and its warnings, under test control."""

    def __init__(self, start=1_000_000.0):
        self.now = start
        self.warnings = []
        self.real = (claim_outage.time, claim_outage.warn_red)

    def __enter__(self):
        claim_outage.time = SimpleNamespace(time=lambda: self.now)
        claim_outage.warn_red = self.warnings.append
        return self

    def __exit__(self, *_exc):
        claim_outage.time, claim_outage.warn_red = self.real


def defers(claims, pr=143):
    try:
        claims.begin_branch_work(pr, "abc", "feature", "alice", "TauCeti")
    except round_mod.GitHubUnavailable as error:
        return error
    raise AssertionError("expected the claim error to defer the work")


def blip_shorter_than_the_bound_waits_then_claims():
    with Harness([2, 2, 0, 2]) as h, FakeClock() as clock:
        assert defers(h.claims).retry_at
        clock.now += 60
        defers(h.claims)
        clock.now += 60
        # The namespace answers: the work is claimed as usual and the outage record is gone.
        assert h.claims.begin_branch_work(143, "abc", "feature", "alice", "TauCeti")
        assert h.heartbeats == [("branch/143", CLAIMS)]
        assert os.environ["TAUCETI_CLAIM_KEY"] == "branch/143"
        assert not (h.state / claim_outage.STATE_FILE).exists()
        assert clock.warnings == []
        h.claims.release()
        # A later blip waits the full bound again, however long ago the first one was.
        clock.now += claim_outage.DEFAULT_WAIT_S
        defers(h.claims)


def outage_longer_than_the_bound_proceeds_unclaimed():
    with Harness([2, 2]) as h, FakeClock() as clock:
        defers(h.claims)
        clock.now += claim_outage.DEFAULT_WAIT_S
        assert h.claims.begin_branch_work(143, "abc", "feature", "alice", "TauCeti")
        # Unclaimed: no lease to renew or release, but the branch CAS is still armed.
        assert h.claims.held is None and h.heartbeats == []
        assert "TAUCETI_CLAIM_KEY" not in os.environ and "TAUCETI_CLAIM_REPO" not in os.environ
        assert os.environ["TAUCETI_PUSH_EXPECT"] == "abc"
        assert os.environ["TAUCETI_PUSH_REMOTE"] == "https://github.com/alice/TauCeti"
        assert len(clock.warnings) == 1 and "UNCLAIMED" in clock.warnings[0], clock.warnings


def retries_do_not_reset_the_bound():
    with Harness([2] * 12) as h, FakeClock() as clock:
        start = clock.now
        for _ in range(10):
            # Each retry is a new round: a fresh Claims, as a new round process would build.
            h.claims = round_mod.Claims(SimpleNamespace(state=h.state), FakeContext())
            error = defers(h.claims)
            # The retry never overshoots the bound by more than a second.
            assert error.retry_at <= start + claim_outage.DEFAULT_WAIT_S + 1, error.retry_at - start
            clock.now += 59
        assert clock.now - start < claim_outage.DEFAULT_WAIT_S
        clock.now = start + claim_outage.DEFAULT_WAIT_S
        # Another candidate does not start a fresh wait: the outage belongs to the namespace.
        assert h.claims.begin_branch_work(144, "def", "other", "bob", "TauCeti")
        assert h.claims.held is None
        assert len(clock.warnings) == 1, clock.warnings


def a_stale_outage_record_is_forgotten():
    with Harness([2, 2]) as h, FakeClock() as clock:
        defers(h.claims)
        clock.now += claim_outage.FORGET_S + 1
        # No failure for half an hour: this is a new outage, which waits again.
        defers(h.claims)


def unrecordable_outage_proceeds_unclaimed():
    with Harness([2]) as h, FakeClock() as clock:
        h.state.rmdir()
        h.state.write_text("not a directory")
        # Without a durable record the wait could never end, so the work runs unclaimed.
        assert h.claims.begin_branch_work(143, "abc", "feature", "alice", "TauCeti")
        assert h.claims.held is None
        assert len(clock.warnings) == 1


def wait_bound_is_configurable():
    with Harness([2]) as h, FakeClock() as clock:
        os.environ["TAUCETI_CLAIM_UNREACHABLE_WAIT_S"] = "0"
        assert h.claims.begin_branch_work(143, "abc", "feature", "alice", "TauCeti")
        assert len(clock.warnings) == 1
    for raw, expected in (("", 600), ("90", 90), ("-1", 600), ("soon", 600)):
        os.environ["TAUCETI_CLAIM_UNREACHABLE_WAIT_S"] = raw
        assert claim_outage.wait_bound() == expected, (raw, claim_outage.wait_bound())
    os.environ.pop("TAUCETI_CLAIM_UNREACHABLE_WAIT_S")


def collisions_do_not_reset_the_bound():
    # A revoked push permission: the namespace is readable (peer-held candidates collide) but no
    # claim can be written. Collisions between the failures must not restart the wait.
    with Harness([1, 2] * 10 + [2]) as h, FakeClock() as clock:
        start = clock.now
        while clock.now - start < claim_outage.DEFAULT_WAIT_S:
            assert not h.claims.begin_branch_work(1, "a", "one", "alice", "TauCeti")
            defers(h.claims, pr=2)
            clock.now += 60
        assert h.claims.begin_branch_work(2, "b", "two", "bob", "TauCeti")
        assert h.claims.held is None


def rotating_keys_keep_the_outage_dated_from_its_first_failure():
    # A different candidate fails every minute for longer than the forgetting interval: the outage
    # still dates from its first failure, so a longer configured bound is reached too.
    with Harness([2] * 200) as h, FakeClock() as clock:
        os.environ["TAUCETI_CLAIM_UNREACHABLE_WAIT_S"] = str(claim_outage.FORGET_S + 600)
        start, pr = clock.now, 1000
        while clock.now - start < claim_outage.FORGET_S + 600:
            defers(h.claims, pr=pr)
            pr += 1
            clock.now += 60
        assert h.claims.begin_branch_work(pr, "abc", "feature", "alice", "TauCeti")
        assert len(clock.warnings) == 1


fails = sum(
    check(name, case)
    for name, case in (
        ("the shared namespace is used for acquire, heartbeat, and release", shared_namespace_lifecycle),
        ("an ungranted operator claims in their own fork, for any PR", fork_namespace_lifecycle),
        ("the PR head repository never becomes the claim repository", head_repository_is_never_the_claim_repository),
        ("explicit CLAIM_REPO remains authoritative", explicit_override),
        ("a skipped candidate cannot leak into the next candidate", skipped_candidate_does_not_leak),
        ("a claim error defers the PR before any agent runs", acquire_error_defers_before_any_agent),
        ("a blip shorter than the bound waits, then claims", blip_shorter_than_the_bound_waits_then_claims),
        (
            "an outage longer than the bound proceeds unclaimed with a warning",
            outage_longer_than_the_bound_proceeds_unclaimed,
        ),
        ("retries and new rounds do not reset the bound", retries_do_not_reset_the_bound),
        ("collisions do not reset the bound", collisions_do_not_reset_the_bound),
        (
            "rotating candidates keep the outage dated from its first failure",
            rotating_keys_keep_the_outage_dated_from_its_first_failure,
        ),
        ("an outage record with no recent failure is forgotten", a_stale_outage_record_is_forgotten),
        ("an outage that cannot be recorded proceeds unclaimed", unrecordable_outage_proceeds_unclaimed),
        ("the bound is configurable", wait_bound_is_configurable),
        (
            "an unreadable claim namespace is an error, not an absent claim",
            unreadable_namespace_is_an_error_not_an_absent_claim,
        ),
        ("list works with safe.bareRepository=explicit", list_claims_with_explicit_bare_repository),
        (
            "a relative remote is resolved from the scratch repository",
            relative_remote_is_resolved_from_the_scratch_repository,
        ),
        ("simultaneous claim creation has one winner and one collision", simultaneous_claim_creates_select_one_worker),
        ("a scratch repository another worker is making is waited for", a_half_made_scratch_repository_is_waited_for),
        (
            "a locked scratch repository never sends a claim to its previous origin",
            a_locked_scratch_repository_never_sends_a_claim_to_its_previous_origin,
        ),
        ("heartbeat child inherits the selected repository", heartbeat_child_uses_selected_repo),
        ("git-safe-push scopes its lease check to the selected repository", safe_push_scopes_claim_repo),
        ("the push and PR wrappers check the claim as its owner", wrappers_check_the_claim_as_its_owner),
        ("a heartbeat whose lease was taken reports it lost at once", heartbeat_lost_lease_cancels_at_once),
        (
            "a heartbeat retries renewal errors while the lease lasts",
            heartbeat_retries_a_renewal_error_while_the_lease_lasts,
        ),
        (
            "a heartbeat gives up before an unrenewed lease can expire",
            heartbeat_gives_up_before_an_unrenewed_lease_can_expire,
        ),
        ("a heartbeat dates the lease from its acquisition", heartbeat_dates_the_lease_from_its_acquisition),
        ("a heartbeat backs off failed Forgejo renewals", heartbeat_backs_off_failed_forgejo_renewals),
        ("a heartbeat keeps GitHub renewal retries flat", heartbeat_keeps_github_renewal_retries_flat),
        (
            "the renewal retry doubles to its cap on Forgejo only",
            renew_retry_interval_doubles_to_its_cap_on_forgejo_only,
        ),
        ("a claim-source setup failure is unavailable, not lost", source_claim_setup_failure_is_unavailable_not_lost),
        ("a renewal that times out is killed with its children", renewal_timeout_kills_its_process_group),
        ("a terminated heartbeat kills its renewal", terminated_heartbeat_kills_its_renewal),
    )
)
print(f"\n{'PASS' if not fails else 'FAIL'}: {fails} mismatch(es)")
sys.exit(1 if fails else 0)
