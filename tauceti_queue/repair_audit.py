"""Worker-owned whole-library verification using main's pinned CI tools and policy files.

Every repair, preparation and rebase verification runs the check set staging runs: the final
build, then the compiled audit driver (import, duplicates, axioms), the module-system check, the
environment lint, the style lint and the dot-notation lint, all at once. The environment lint
first covers only the modules changed since the base, as an ordinary PR's preflight does; when
that round finds nothing in any check, the whole-library lint runs before the checks pass, so a
pass always includes it. Every finding of one round returns to the existing repair loop
together; staging remains the authoritative landing verdict.

Check phases and sampled process-tree RSS are measured in existing task logs. The compiled checks
read the build outputs through read-only mounts while they run together under the caller's build
lock. Every check is joined before cleanup.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from pathlib import Path

from tauceti_queue import diagnostics, repair_sandbox, repair_tools

WORK_DIR = Path(".lake") / "tauceti-repair-audit"
# Under the TauCetiTools checkouts' root: the trusted pin and policy files read for each check.
POLICY_DIR = "policy"
# Under the same root, outside every candidate-writable directory (decision 200): each check's own
# materialized scripts and scope files, and the compiled drivers, one directory per driver key. The
# checks mount both read-only, so code the candidate runs can change neither the verifier nor its
# inputs.
VERIFIER_DIR = "verifier"
# In a pristine driver root: which seed packages its drivers were built against (part of the driver key).
SEED_FILE = "seed-packages"
DRIVERS_DIR = "drivers"
SETTINGS_FILE = "audit.json"  # in .tauceti-repair: what the agent's build script needs to run the checks
ERRORS_FILE = "errors.jsonl"  # repair_stream's error list, in .tauceti-repair
TOOLS_DIR = "tauceti-tools"  # under the worker's root: one TauCetiTools checkout per commit
URL_VARIABLE = "TAUCETI_QUEUE_TOOLS_URL"  # a ``{repo}`` template; tests point it at a local repository
DEFAULT_URL = "https://github.com/{repo}.git"
ENABLE_VARIABLE = "TAUCETI_QUEUE_WORKER_AUDITS"
AUDIT_TIMEOUT_SECONDS = 3000  # sandbox-build.sh's liveness budget for the audit driver
# The most changed modules the first environment lint covers before the whole-library lint takes
# its place. In changed-only mode ``lint-env.sh`` writes every selected module into one
# ``#[`A, `B, ...]`` array literal in its docstring-scan driver, and Lean's code generator stops
# with "maximum recursion depth reached" a little under 3,000 elements (v4.37.0-rc1, real
# TauCeti module names). Half that keeps a margin for longer names and toolchain changes.
CHANGED_LINT_MODULE_LIMIT = 1500
# The early changed-module lint (`early_lint`): a prepare's first verification runs the environment lint
# on the changed modules right after its green build, before the audit, and hands what it finds to the
# agent's session. On tauchonki2 that lint took 24 to 40 s and peaked at 10 to 14 GB (3 to 4 Dec 2026),
# so it takes the heavy-check lock, but waits for it only briefly and is stopped well before a timeout
# could matter: past either limit the verification carries on as without it. With the whole library
# imported and the neighbours it takes 39 to 83 s on tauchonki2, but on a busy host its docstring scan alone
# took 164 s (task 2265, 10 Dec 2026): 300 s stopped that lint before it reported the two `simpNF` findings
# the checks' changed-only lint then found, and the failed verification cost 29 minutes of checks.
EARLY_LINT_TIMEOUT_SECONDS = 600
EARLY_DUPLICATES_TIMEOUT_SECONDS = 300  # the duplicate check beside it: 27 to 51 s there
EARLY_LINT_LOCK_WAIT_SECONDS = 120
# The checks' style and dot-notation lints run beside the early checks too (ref 499), the style lint on the
# changed modules only (`source_lint_jobs`). They run once as the agent's session starts (`source_lints`),
# before the agent edits anything, so its own slips were first seen by the full verification: in 4 of 8
# prepares on 20 and 21 Dec 2026 (tasks 2634, 2642, 2648, 2659) the first verification failed on exactly one
# style finding, a line over 100 characters in a file the agent had just edited, costing 7 to 11 minutes.
# They need neither a build nor the heavy-check lock. Past this the early run of either is stopped.
EARLY_SOURCE_LINT_TIMEOUT_SECONDS = 300
EARLY_LOG_PREFIX = "early-"  # their logs, beside the checks' own
# The early lint imports the whole library, as the whole-library lint does, and still lints only its
# scope (``lint-env.sh``'s ``LINT_IMPORT_ALL``, TauCetiTools #457; `lint_env_imports_all`). Some verdicts
# depend on the imports: a `simpNF` or `checkType` check that stops at its heartbeat limit with every
# module's instances and simp lemmas loaded passes in the scope's own closure. Every finding the early
# lint missed in tasks 1972 and 1982 (4 Dec 2026) was one: `simpNF` "(deterministic) timeout at
# `typeclass`" on 3 lemmas in 1972's changed modules and on `inverseCartier_units_inv_smul_ι_D` in 1982's,
# each costing one more 15-minute verification. A whole-library import needs about one whole-library lint
# shard's memory (the two shards peaked at 88 GB together, against 12.8 GB for 1982's early lint), which
# the heavy-check lock already allows for. A pin without the variable lints in the scope's closure.
IMPORT_ALL_VARIABLE = "LINT_IMPORT_ALL"
IMPORTED_ALL = re.compile(r"^lint-env: linting \d+ selected module\(s\) with all \d+ modules imported\.$", re.M)
# The early lint also takes unchanged modules near a changed module that adds a simp attribute: those
# within this many project import steps of it that declare simp lemmas themselves (`lint_neighbours`).
# A new simp lemma takes an older one out of simp normal form in the modules it builds on, which the
# changed modules' own lint never lints: batch 1514's prepare (task 1964, 4 Dec 2026) added a simp lemma
# in `WalkingAdjunction/Ordinal/BotAction.lean` that broke one in `Ordinal/Mixed.lean` (one step) and one
# in `WalkingAdjunction/BotOrdinal.lean` (two steps). There, two steps added 620 modules to the 574
# changed ones; the scope stops at `CHANGED_LINT_MODULE_LIMIT`, nearest modules first.
EARLY_LINT_NEIGHBOUR_DEPTH = 2
# The sources are the candidate's: `lint_neighbours` reads at most this much of each, all in linear time,
# and gives up (the changed modules alone are linted) past this many seconds. It took 0.3 s at task 1964's tip.
NEIGHBOUR_SOURCE_BYTES = 4 << 20
NEIGHBOUR_READ_BYTES = 256 << 20  # all sources read together
NEIGHBOUR_DIFF_BYTES = 256 << 20  # the diff since the base, read line by line
NEIGHBOUR_LINE_BYTES = 1 << 20  # a longer diff line is read in pieces of this size
NEIGHBOUR_SECONDS = 30
# The openers of a simp attribute: `@[simp]`, `@[simps]`, `@[reassoc (attr := simp)]`, `attribute [simp] ...`
# (`has_simp_attribute`). Only the attribute's first line is read.
ATTRIBUTE_OPENER = re.compile(r"@\[|\battribute[ \t]*\[")
SIMP_WORD = re.compile(r"\bsimps?\b")
PROJECT_MODULE = re.compile(r"TauCeti(?:\.[A-Za-z_][A-Za-z0-9_']*)+")
DRIVER_FAILURE = "LINT-ENV: FAIL \u2014 driver failure"  # lint-env.sh's fail() line for its own drivers
# lint-env.sh's `@[nolint]` ratchet (its step 1b): the failure lists each unaccounted application as an
# indented `<linter> <declaration>` line under its header and names no module, so `findings_of` reads only
# the fail line (`nolint_findings`).
NOLINT_RATCHET_FAILURE = "LINT-ENV: FAIL \u2014 unaccounted '@[nolint]' application(s)"
NOLINT_RATCHET_HEADER = "lint-env: @[nolint <linter>] application(s) under TauCeti/ not accounted for in "
# The declaration may be a quoted name with spaces (`TauCeti.«a b»`): the rest of the line.
NOLINT_RATCHET_PAIR = re.compile(r"^  ([A-Za-z_][A-Za-z0-9_]*) (\S.*)$")
# Driver processes for the whole-library lint (lint-env.sh's LINT_SHARDS; scoped lints ignore it).
# Each imports the whole library and lints every second declaration. On chungus2 two shards took
# the linters phase from 514 s to 234 s, and four to 177 s. Up to three repair workers share
# tauchonki2's 96 cores with a staging guest, so two shards of 16 threads keep three concurrent
# full lints within the host. Only inside the sandbox, though: lint-env.sh starts each shard in its
# own process group, and without bwrap's --unshare-pid --die-with-parent nothing would collect the
# shards when ``_sandboxed`` kills its own group on a timeout.
LINT_SHARDS = "2"
# Threads per shard of the whole-library lint of the critical prepare (the next head's pre-rebased
# chain, ``repair_task.pre_rebased``), the queue's critical path: lint-env.sh's default is 16. The
# heavy-check lock runs one such lint on the host at a time, so two shards of 32 take 64 of tauchonki2's
# 96 cores; a third shard would add about 35 GB more (ref-563, section 5). Other tasks keep the default.
CRITICAL_LINT_THREADS = 32
# ``lint-env.sh --prepare DIR`` (TauCetiTools #377) writes the module lists, docstring-scan source,
# nonce and marker that fix its drivers' scope to DIR and makes them read-only; a run given DIR in
# LINT_ENV_INPUTS reads them from there instead of generating them under the candidate-writable
# ``$TMPDIR`` (``.lake/tmp`` in the sandbox), where code the docstring scan runs could shrink them.
LINT_PREPARE_OPTION = "--prepare"
# ``lint-env.sh --docscan-only`` (decision 292, option C) runs only the whole-library lint's docstring
# scan and ``@[nolint]`` ratchet, and with LINT_DOCSCAN_SAVE writes the scan's output to a file when it
# passes; a whole-library run given that file, sealed, in LINT_DOCSCAN_RESULT validates it again and
# reads it instead of scanning. The first stage runs it when its own lint is the changed-only one, so a
# docstring finding comes with the other first-stage findings and the second stage does not spend the
# scan's minutes (78 s on tauchonki2). A pin without the option runs the scan in the second stage.
# Validation cannot authenticate the saved file (candidate code the scan started can outlive it and
# rewrite the file keeping every tally), so the worker reads the scan's stdout through a pipe, takes the
# file only when its SHA-256 equals the one digest line there, and copies it to a directory the scan's
# job never saw. A lint that rejects the copy (``DOCSCAN_REJECTED``) runs again with its own scan.
DOCSCAN_OPTION = "--docscan-only"
DOCSCAN_DIR = "docscan"  # under the check's verifier directory, writable only by the scan's own job
DOCSCAN_SEALED_DIR = "docscan-sealed"  # made after that job ended, for the copy the lint reads
DOCSCAN_FILE = "docscan.txt"
DOCSCAN_DIGEST = re.compile(r"^LINT-ENV-DOCSCAN-SHA256 ([0-9a-f]{64})$", re.M)
DOCSCAN_REJECTED = "driver failure: the saved docstring scan was rejected"
MODULE_PATH = re.compile(r"^TauCeti(/[A-Za-z_][A-Za-z0-9_']*)+\.lean$")
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA = re.compile(r"^[0-9a-f]{40}$")
TAIL_LINES = 30
TAIL_CHARS = 2000


# The host-wide lock that lets one repair worker at a time run the checks' memory-heavy part: the
# audit and the environment lint together, then the whole-library lint (decision 219, option C). On
# tauchonki2 the whole-library lint peaked at about 72 GB RSS and the audit at about 33 GB; three
# repair workers running them at once on the 125 GB host pushed it into swap until systemd-oomd
# killed a repair unit, losing its claimed work. The lock is a flock on ``HEAVY_LOCK_VARIABLE``'s
# path, else ``HEAVY_LOCK_FILE`` in the parent of the task root (``TAUCETI_QUEUE_TASK_ROOT``), which
# the workers on one host share (``~/TauCetiQueue-data``). With neither set, or when the file
# cannot be opened, the checks run unserialized and the record says why.
HEAVY_LOCK_VARIABLE = "TAUCETI_QUEUE_HEAVY_CHECK_LOCK"
HEAVY_LOCK_FILE = "heavy-checks.lock"
HEAVY_LOCK_POLL_SECONDS = 5.0
HEAVY_LOCK_REPORT_SECONDS = 300.0
# Beside the lock: priority waiters hold a shared flock on it while they wait (`heavy_lock`).
HEAVY_LOCK_WAITERS_SUFFIX = ".priority"
HEAVY_LOCK_PROBES = 3
HEAVY_LOCK_PROBE_INTERVAL = 0.05


class Unavailable(RuntimeError):
    """A check could not run at all (as opposed to running and reporting a finding)."""


class Cancelled(Unavailable):
    """The task was cancelled (stopped, or its claim lost) while waiting for the heavy-check lock."""


class LockBusy(Unavailable):
    """Another worker held the heavy-check lock for longer than the caller would wait (``max_wait``)."""


def enabled(environ: dict | None = None) -> bool:
    value = (os.environ if environ is None else environ).get(ENABLE_VARIABLE, "1").strip().lower()
    return value not in ("0", "false", "no", "off")


# ----------------------------------------------------------------------------------------------
# Settings for the agent's build script


def write_settings(
    worktree: Path,
    *,
    base: str,
    tools_root: Path,
    lake: tuple[str, ...] = ("lake",),
    logdir: Path | None = None,
    policy_commit: str | None = None,
    priority: bool = False,
    full: bool = True,
    critical: bool = False,
) -> Path:
    """``.tauceti-repair/audit.json``: the base the lint scope is taken against, where the TauCetiTools
    checkouts live and the Lake command, for ``.tauceti-repair/build``; and the ``policy_commit``
    (the queue's canonical commit when the task was claimed) whose ``tauceti.toml`` and ``scripts/``
    the checks take their TauCetiTools pin and policy files from, as staging takes them from ``main``;
    and ``priority``, the task's for the heavy-check lock (`heavy_lock`). The agent can edit the file, so
    at worst it moves its own checks ahead in the lock's queue: the lock still runs one at a time.
    ``full`` false (a ``prepare`` task) makes the helper's checks leave the audit's whole-library steps to
    CI, as the worker's own do (`check`). ``critical`` (the critical prepare) gives the helper's
    whole-library lint ``CRITICAL_LINT_THREADS``, as the worker's own (`check`); an agent that sets it
    only gets that fixed width, under the same lock."""
    path = worktree / repair_tools.TOOLS_DIR / SETTINGS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    settings = {"base": base, "tools_root": str(tools_root), "lake": list(lake)}
    if logdir is not None:
        settings["logdir"] = str(logdir)
    if policy_commit and SHA.match(policy_commit):
        settings["policy_commit"] = policy_commit
    if priority:
        settings["priority"] = True
    if not full:
        settings["full"] = False
    if critical:
        settings["critical"] = True
    path.write_text(json.dumps(settings))
    return path


def read_settings(worktree: Path) -> dict | None:
    try:
        data = json.loads((worktree / repair_tools.TOOLS_DIR / SETTINGS_FILE).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not data.get("base") or not data.get("tools_root"):
        return None
    return data


# ----------------------------------------------------------------------------------------------
# The pinned TauCetiTools scripts


def tools_pin(worktree: Path) -> tuple[str, str]:
    """``(repo, ref)`` of ``[tools.tools]`` in the worktree's ``tauceti.toml``."""
    path = worktree / "tauceti.toml"
    if not path.is_file():
        raise Unavailable("the worktree has no tauceti.toml naming the TauCetiTools pin")
    try:
        return parse_tools_pin(path.read_text())
    except OSError as error:
        raise Unavailable(f"tauceti.toml: {error}") from error


def parse_tools_pin(text: str) -> tuple[str, str]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise Unavailable(f"tauceti.toml: {error}") from error
    section = data.get("tools")
    tools = section.get("tools") if isinstance(section, dict) else None
    if not isinstance(tools, dict):
        raise Unavailable("tauceti.toml: missing [tools.tools]")
    repo, ref = str(tools.get("repo") or ""), str(tools.get("ref") or "")
    if not REPO.match(repo) or not (ref == "main" or SHA.match(ref)):
        raise Unavailable(
            f"tauceti.toml: [tools.tools] needs repo and ref main or a 40-hex SHA, found {repo!r} {ref!r}"
        )
    return repo, ref


def _run(argv: list, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run([str(a) for a in argv], text=True, capture_output=True, check=False, **kwargs)


def _tail(text: str) -> str:
    return "\n".join(text.strip().splitlines()[-TAIL_LINES:])[-TAIL_CHARS:]


def tools_checkout(tools_root: Path, repo: str, ref: str) -> Path:
    """``tools_root/<sha>``, a checkout of TauCetiTools at ``ref``, fetched on first use.

    ``main`` is resolved to its current commit on every call, so its name is the commit audited."""
    url = os.environ.get(URL_VARIABLE, DEFAULT_URL).format(repo=repo)
    if not SHA.match(ref):
        try:
            proc = _run(["git", "ls-remote", url, f"refs/heads/{ref}"], timeout=60)
        except subprocess.TimeoutExpired as error:
            raise Unavailable(f"resolving {repo}@{ref}: {error}") from error
        resolved = proc.stdout.split()[:1] if proc.returncode == 0 else []
        if not resolved or not SHA.match(resolved[0]):
            raise Unavailable(f"resolving {repo}@{ref}: {_tail(proc.stderr or proc.stdout) or 'no such branch'}")
        ref = resolved[0]
    dest = tools_root / ref
    if (dest / "tauceti_tools").is_dir():
        return dest
    tools_root.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix=f".{ref[:12]}-", dir=tools_root))
    try:
        for argv in (
            ["git", "init", "--quiet", scratch],
            ["git", "-C", scratch, "fetch", "--quiet", "--depth", "1", url, ref],
            ["git", "-C", scratch, "checkout", "--quiet", "--detach", ref],
        ):
            proc = _run(argv, timeout=600)
            if proc.returncode != 0:
                raise Unavailable(f"fetching {repo}@{ref[:12]}: {_tail(proc.stderr or proc.stdout)}")
        try:
            os.rename(scratch, dest)
        except OSError:
            if not (dest / "tauceti_tools").is_dir():  # another worker's fetch did not win the rename either
                raise
    except subprocess.TimeoutExpired as error:
        raise Unavailable(f"fetching {repo}@{ref[:12]}: {error}") from error
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return dest


def policy_tree(worktree: Path, commit: str, tools_root: Path) -> Path:
    """A fresh directory under ``tools_root/policy`` holding ``tauceti.toml`` and ``scripts/`` exactly as
    ``commit`` has them, read from the worktree's object store (fetched from ``origin`` when missing),
    never from the worktree's files: the trusted TauCetiTools pin and policy files a verification uses
    (decision 200). It is made for each check at an unpredictable path outside every sandbox bind, so no
    earlier candidate code can have planted anything in it or aimed a link at it; the caller removes it."""

    def run(argv: list) -> subprocess.CompletedProcess:
        try:
            return _run(["git", "-C", worktree, *argv], timeout=300)
        except subprocess.TimeoutExpired as error:
            raise Unavailable(f"reading the policy commit {commit[:12]}: {error}") from error

    if not SHA.match(commit):
        raise Unavailable(f"policy commit {commit!r} is not a commit SHA")
    if run(["cat-file", "-e", f"{commit}^{{commit}}"]).returncode != 0:
        run(["fetch", "--quiet", "origin", commit])
        if run(["cat-file", "-e", f"{commit}^{{commit}}"]).returncode != 0:
            raise Unavailable(f"the policy commit {commit[:12]} is not in the clone")
    parent = tools_root / POLICY_DIR
    parent.mkdir(parents=True, exist_ok=True)
    dest = Path(tempfile.mkdtemp(prefix=f"{commit[:12]}-", dir=parent))
    try:
        shown = run(["show", f"{commit}:tauceti.toml"])
        if shown.returncode != 0:
            raise Unavailable(f"the policy commit {commit[:12]} has no tauceti.toml")
        (dest / "tauceti.toml").write_text(shown.stdout)
        archive = dest / "scripts.tar"
        listed = run(["archive", "--format=tar", "-o", str(archive), commit, "scripts"])
        if listed.returncode != 0:
            raise Unavailable(f"the policy commit {commit[:12]} has no scripts/: {_tail(listed.stderr)}")
        try:
            unpacked = _run(["tar", "-xf", archive, "-C", dest], timeout=300)
        except subprocess.TimeoutExpired as error:
            raise Unavailable(f"unpacking the policy commit's scripts/: {error}") from error
        archive.unlink(missing_ok=True)
        if unpacked.returncode != 0 or not (dest / "scripts").is_dir():
            raise Unavailable(f"unpacking the policy commit's scripts/: {_tail(unpacked.stderr)}")
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return dest


def materialize(checkout: Path, worktree: Path, dest: Path) -> Path:
    """The TauCetiTools setup action's ``materialize`` of the shared scripts, with the worktree's
    ``scripts/`` as the policy directory (baselines, allowlists)."""
    shutil.rmtree(dest, ignore_errors=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    argv = [sys.executable, "-m", "tauceti_tools", "materialize", dest]
    argv += ["--conf", worktree / "tauceti.toml", "--policy-dir", worktree / "scripts"]
    env = {**os.environ, "PYTHONPATH": str(checkout)}
    try:
        proc = _run(argv, cwd=checkout, env=env, timeout=300)
    except subprocess.TimeoutExpired as error:
        raise Unavailable(f"materializing the TauCetiTools scripts: {error}") from error
    if proc.returncode != 0 or not dest.is_dir():
        raise Unavailable(f"materializing the TauCetiTools scripts: {_tail(proc.stderr or proc.stdout)}")
    return dest


def _sandboxed(
    argv: list,
    worktree: Path,
    env: dict,
    extra: dict | None,
    log: Path,
    timeout: float | None,
    *,
    read_only_build: bool = False,
    ro_binds: tuple[Path, ...] = (),
    rw_binds: tuple[Path, ...] = (),
    cap_jobs: bool = True,
    pipe_output: bool = False,
    read_only_root_build: bool = False,
    cancel=None,
) -> dict:
    """``argv`` in the build sandbox with ``extra`` set inside it; output to ``log``. ``ro_binds`` and
    ``rw_binds`` are host directories outside the worktree made visible inside it, read-only or writable,
    at the same paths (the verifier's own directories). Builds keep the repair Lean job cap; the audit
    and lint drivers pass ``cap_jobs=False`` (decision 219, option B): ``lint-env.sh`` picks its shards'
    threads itself (16 unless ``LEAN_NUM_THREADS`` says otherwise), and the heavy-check lock, not the
    cap, bounds those checks' memory. With ``pipe_output`` the output reaches the log through a pipe and
    ``output`` is what came through it: code in the sandbox can add to a pipe, never rewrite it, while the
    log file's descriptor would let it truncate the log."""
    extra = {k: str(v) for k, v in (extra or {}).items()}
    run_env = {**env, **extra}
    wrapped = repair_sandbox.sandboxed_lake(
        [str(a) for a in argv], worktree, run_env, extra_env=extra, cap_jobs=cap_jobs
    )
    if (ro_binds or rw_binds) and "--remount-ro" in wrapped:
        # Before the root becomes read-only: bwrap creates the mount points on it.
        at = wrapped.index("--remount-ro")
        binds = [
            arg for path in ro_binds for arg in ("--ro-bind", str(Path(path).resolve()), str(Path(path).resolve()))
        ]
        binds += [arg for path in rw_binds for arg in ("--bind", str(Path(path).resolve()), str(Path(path).resolve()))]
        wrapped[at:at] = binds
    if (read_only_build or read_only_root_build) and not repair_sandbox.disabled():
        # ``read_only_root_build``: only the worktree's own build outputs, leaving the packages' writable.
        boundary = wrapped.index("--")
        packages = [] if not read_only_build else list(worktree.glob(".lake/packages/*/.lake/build"))
        for build in [worktree / ".lake/build", *packages]:
            if build.is_dir():
                wrapped[boundary:boundary] = ["--ro-bind", str(build.resolve()), str(build.resolve())]
                boundary += 3
    started = time.monotonic()
    started_at = time.time()
    peak = 0
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("ab") as handle:
        handle.write(f"$ {' '.join(str(a) for a in argv)}\n".encode())
        handle.flush()
        start = handle.tell()
        captured = bytearray()
        try:
            with subprocess.Popen(
                wrapped,
                cwd=worktree,
                env=run_env,
                stdout=subprocess.PIPE if pipe_output else handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            ) as proc:
                pump = None
                if pipe_output:

                    def copy() -> None:
                        for chunk in iter(lambda: proc.stdout.read1(1 << 16), b""):
                            captured.extend(chunk)
                            handle.write(chunk)

                    pump = threading.Thread(target=copy, name="sandboxed-output", daemon=True)
                    pump.start()
                try:
                    while True:
                        peak = max(peak, process_tree_rss(proc.pid))
                        if cancel is not None and cancel.is_set():
                            raise subprocess.TimeoutExpired(wrapped, 0)  # stopped: killed below like a timeout
                        if timeout is not None and time.monotonic() - started >= timeout:
                            raise subprocess.TimeoutExpired(wrapped, timeout)
                        try:
                            rc = proc.wait(timeout=0.2)
                            break
                        except subprocess.TimeoutExpired:
                            pass
                finally:
                    # Also collect a failed sibling; no check child outlives this task.
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
                    if pump is not None:
                        pump.join(30)  # the sandbox's end closes the pipe; unsandboxed, a stray child may not
        except subprocess.TimeoutExpired:
            rc = 124
        except OSError as error:
            handle.write(f"{error}\n".encode())
            rc = 127
    if pipe_output:
        output = bytes(captured).decode("utf-8", errors="replace")
    else:
        with log.open("rb") as handle:
            handle.seek(start)
            output = handle.read().decode("utf-8", errors="replace")
    return {
        "rc": rc,
        "sampled_peak_rss_bytes": peak,
        "seconds": round(time.monotonic() - started, 1),
        "started_at": started_at,
        "finished_at": time.time(),
        "log": str(log),
        "output": output,
    }


def process_tree_rss(pid: int) -> int:
    """Best-effort sampled RSS, including bwrap and all descendants; telemetry only."""
    total = 0
    pending = [pid]
    seen = set()
    while pending:
        child = pending.pop()
        if child in seen:
            continue
        seen.add(child)
        try:
            status = Path(f"/proc/{child}/status").read_text()
            total += next(int(line.split()[1]) * 1024 for line in status.splitlines() if line.startswith("VmRSS:"))
            # Linux attributes each fork to the spawning thread. Lake starts
            # executables from its task pool, so the leader's children file alone
            # misses the audit/lint processes that consume most of the memory.
            for children in Path(f"/proc/{child}/task").glob("*/children"):
                with contextlib.suppress(OSError, ValueError):
                    pending.extend(int(n) for n in children.read_text().split())
        except (OSError, ValueError, StopIteration):
            continue
    return total


def heavy_lock_path(env: dict) -> Path | None:
    """Where the host-wide lock on the checks' memory-heavy part lives, or ``None`` for no lock."""
    explicit = (env.get(HEAVY_LOCK_VARIABLE) or "").strip()
    if explicit:
        return None if explicit.lower() in ("0", "off", "none") else Path(explicit)
    task_root = (env.get("TAUCETI_QUEUE_TASK_ROOT") or "").strip()
    return Path(task_root).resolve().parent / HEAVY_LOCK_FILE if task_root else None


def _say(message: str) -> None:
    print(f"[repair-audit] {message}", flush=True)


class HeavyLock:
    """The held heavy-check lock, as `heavy_lock` yields it. `yield_to_priority` lets a priority waiter
    run between two of the holder's phases."""

    def __init__(self, descriptor=None, waiters=None, acquire=None, info: dict | None = None):
        self._descriptor = descriptor
        self._waiters = waiters
        self._acquire = acquire
        self._info = info if info is not None else {}

    def priority_waiting(self) -> bool:
        """Whether a priority task waits for the lock (`heavy_lock`'s ``priority``). False when this holder
        is one itself, or when there is no lock or no waiter file to tell."""
        if self._descriptor is None or self._waiters is None or self._info.get("priority"):
            return False
        # A waiter without priority holds the file exclusively for the two system calls of an attempt
        # (`heavy_lock`'s ``take``); only a registered priority waiter keeps it from us for longer.
        for _ in range(HEAVY_LOCK_PROBES):
            try:
                fcntl.flock(self._waiters, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                time.sleep(HEAVY_LOCK_PROBE_INTERVAL)
                continue
            except OSError:
                return False
            fcntl.flock(self._waiters, fcntl.LOCK_UN)
            return False
        return True

    def yield_to_priority(self, phase: str) -> bool:
        """Between two phases of a holder without priority: when a priority task waits, release the lock
        and wait to take it again (as `heavy_lock` waits; `Cancelled` when cancelled meanwhile), so that
        task runs its checks first. The next phase starts only once this worker holds the lock again, so
        still one worker at a time runs heavy checks. Whether it yielded."""
        if not self.priority_waiting():
            return False
        fcntl.flock(self._descriptor, fcntl.LOCK_UN)
        _say(f"released {self._info['path']} before {phase}: a task on the queue's critical path waits for it")
        yielded = {"phase": phase}
        self._info.setdefault("yielded", []).append(yielded)
        self._acquire(yielded)
        return True


def _heavy_lock_waiters(path: Path):
    """The descriptor of the file beside the lock where priority waiters register (a shared flock while
    they wait), or None when it cannot be opened: then nobody has priority, as before it existed."""
    try:
        return os.open(
            path.with_name(path.name + HEAVY_LOCK_WAITERS_SUFFIX),
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
    except OSError:
        return None


@contextlib.contextmanager
def heavy_lock(
    env: dict, record: dict, logdir: Path, cancel=None, max_wait: float | None = None, *, priority: bool = False
):
    """Hold the host-wide heavy-check lock (``heavy_lock_path``) for the block, waiting for as long as
    another worker holds it, or until ``cancel`` (an event) is set, which raises `Cancelled`, or for at
    most ``max_wait`` seconds when given, which raises `LockBusy`. Yields a `HeavyLock`.
    ``record["heavy_lock"]`` gets its path, the seconds waited and held, and the wait is printed to the
    worker's log when it starts, every few minutes and when it ends, and written to
    ``logdir/heavy-lock-wait.json`` while it lasts, so a waiting task is visible. A lock file that
    cannot be opened is logged and recorded, and the checks run without it: a broken lock path must
    not stop every repair.

    A ``priority`` waiter (a task on the queue's critical path, ``repair_task.heavy_check_priority``)
    holds a shared flock on the waiters file beside the lock while it waits. A waiter without priority
    takes the lock only while it can take that file exclusively, so it never starts its checks ahead of
    a waiting priority task, and a holder without priority releases the lock between its phases for one
    (`HeavyLock.yield_to_priority`). A running check is never stopped for it. When the waiters file
    cannot be opened, every waiter is treated alike, as before."""
    path = heavy_lock_path(env)
    if path is None:
        record["heavy_lock"] = {"skipped": "no lock path"}
        yield HeavyLock()
        return
    info: dict = {"path": str(path)}
    if priority:
        info["priority"] = True
    record["heavy_lock"] = info
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as error:
        info["skipped"] = f"cannot open the lock: {error}"
        _say(f"heavy checks run without the host lock: {info['skipped']}")
        yield HeavyLock()
        return
    waiters = _heavy_lock_waiters(path)
    marker = logdir / "heavy-lock-wait.json"

    def take() -> bool:
        if waiters is None or priority:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                return False
        # Holding the waiters file exclusively while taking the lock: a priority waiter that registers
        # meanwhile waits for this attempt, and a registered one makes it fail.
        try:
            fcntl.flock(waiters, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        finally:
            fcntl.flock(waiters, fcntl.LOCK_UN)

    def acquire(slot: dict, limit: float | None = None) -> None:
        """Wait for the lock as the docstring says; ``slot["waited_seconds"]`` is the wait."""
        waited_from = time.monotonic()
        waiting = False
        registered = False
        reported = waited_from
        try:
            while True:
                if priority and waiters is not None and not registered:
                    # Fails only during another waiter's attempt, which lasts two system calls.
                    with contextlib.suppress(BlockingIOError):
                        fcntl.flock(waiters, fcntl.LOCK_SH | fcntl.LOCK_NB)
                        registered = True
                if take():
                    break
                now = time.monotonic()
                if cancel is not None and cancel.is_set():
                    slot["waited_seconds"] = round(now - waited_from, 1)
                    _say(f"stopped waiting for {path}: the task was cancelled")
                    with contextlib.suppress(OSError):
                        marker.unlink(missing_ok=True)
                    raise Cancelled(f"cancelled while waiting for the heavy-check lock {path}") from None
                if limit is not None and now - waited_from >= limit:
                    slot["waited_seconds"] = round(now - waited_from, 1)
                    _say(f"stopped waiting for {path} after {slot['waited_seconds']}s")
                    with contextlib.suppress(OSError):
                        marker.unlink(missing_ok=True)
                    raise LockBusy(f"the heavy-check lock {path} was still held after {round(limit)}s") from None
                if not waiting:
                    waiting = True
                    _say(
                        f"waiting for {path}: another repair worker is running its heavy checks"
                        + (" (this task has priority)" if registered else "")
                    )
                    with contextlib.suppress(OSError):
                        logdir.mkdir(parents=True, exist_ok=True)
                        marker.write_text(json.dumps({"path": str(path), "since": time.time()}) + "\n")
                elif now - reported >= HEAVY_LOCK_REPORT_SECONDS:
                    reported = now
                    _say(f"still waiting for {path} after {round(now - waited_from)}s")
                if cancel is not None:
                    cancel.wait(HEAVY_LOCK_POLL_SECONDS)
                else:
                    time.sleep(HEAVY_LOCK_POLL_SECONDS)
        finally:
            if registered:
                fcntl.flock(waiters, fcntl.LOCK_UN)
        slot["waited_seconds"] = round(time.monotonic() - waited_from, 1)
        if waiting:
            _say(f"took {path} after waiting {slot['waited_seconds']}s")
            with contextlib.suppress(OSError):
                marker.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            os.ftruncate(descriptor, 0)
            os.write(descriptor, f"{os.getpid()}\n".encode())

    try:
        acquire(info, max_wait)
        held_from = time.monotonic()
        handle = HeavyLock(descriptor, waiters, acquire, info)
        try:
            yield handle
        finally:
            rewaited = sum(y.get("waited_seconds") or 0 for y in info.get("yielded", []))
            info["held_seconds"] = round(time.monotonic() - held_from - rewaited, 1)
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)
        if waiters is not None:
            os.close(waiters)


def _driver_key(worktree: Path, ref: str) -> str:
    digest = hashlib.sha256(ref.encode())
    # A pristine driver root (`pristine_driver_root`) also names the seed packages it builds against.
    for name in ("lean-toolchain", "lake-manifest.json", *((SEED_FILE,) if (worktree / SEED_FILE).is_file() else ())):
        path = worktree / name
        digest.update(path.read_bytes() if path.is_file() else b"-")
    return digest.hexdigest()


DRIVER_SCRIPT = (
    'bash "$1/build-lint-driver.sh" "$2" "$1/LintEnvDriver.lean" "$3" && bash "$1/build-audit-driver.sh" "$2" "$1" "$3"'
)
DRIVER_EXES = ("lint-env-driver", "audit-driver")


def toolchain_executable(worktree: Path, env: dict, name: str) -> str | None:
    """The absolute path of ``name`` in the toolchain the worktree's ``lean-toolchain`` names, under elan's
    read-only toolchains, or None."""
    try:
        pin = (worktree / "lean-toolchain").read_text().strip()
    except OSError:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+:[A-Za-z0-9_.+-]+", pin):
        return None
    directory = pin.replace("/", "--").replace(":", "---")
    path = repair_sandbox._elan_home(env) / "toolchains" / directory / "bin" / name
    return str(path) if path.is_file() and not path.is_symlink() else None


def pristine_driver_root(worktree: Path, tools_root: Path, ref: str, env: dict) -> Path | None:
    """A project root for the driver builds that candidate code has never written, or None: only the
    toolchain pin (copied) and the worker's shared seed packages, under ``tools_root/drivers/root-<key>``.
    The packages are the target the worker itself recorded when it linked the worktree's ``.lake/packages``
    (``repair_sandbox.linked_packages``; the link itself is build state and never followed), and only one
    inside a configured read-only tree, never another worktree's ``.lake``. Staging builds its drivers
    before any candidate code runs; this is the worker's equivalent."""
    recorded = repair_sandbox.linked_packages(worktree)
    if len(recorded) != 1:
        return None
    shared = recorded[0]
    if shared != shared.resolve() or not any(shared.is_relative_to(t) for t in repair_sandbox._read_only_trees(env)):
        return None
    if not (shared / "batteries" / "Batteries" / "Tactic" / "Lint.lean").is_file():
        return None
    try:
        toolchain = (worktree / "lean-toolchain").read_text()
        manifest = (
            (worktree / "lake-manifest.json").read_text() if (worktree / "lake-manifest.json").is_file() else None
        )
        batteries = (
            (shared / "batteries" / "lake-manifest.json").read_bytes()
            if (shared / "batteries" / "lake-manifest.json").is_file()
            else b""
        )
    except OSError:
        return None
    # The cached drivers are keyed by the pin, the toolchain, the dependency manifest and the seed itself
    # (its path and Batteries' own manifest), so a changed seed never reuses an older driver.
    # "pool-free": drivers built before decision 202 could restore outputs from a pool; none is reused.
    seed = f"{shared}\n{hashlib.sha256(batteries).hexdigest()}\npool-free\n"
    root = (
        tools_root
        / DRIVERS_DIR
        / f"root-{hashlib.sha256((_driver_key(worktree, ref) + seed).encode()).hexdigest()[:24]}"
    )
    lake_dir = root / ".lake"
    lake_dir.mkdir(parents=True, exist_ok=True)
    (root / "lean-toolchain").write_text(toolchain)
    if manifest is not None:
        (root / "lake-manifest.json").write_text(manifest)
    (root / SEED_FILE).write_text(seed)
    link = lake_dir / "packages"
    if link.is_symlink() and link.resolve() != shared:
        link.unlink()
    if not link.is_symlink():
        link.symlink_to(shared)
    return root


def build_drivers(
    worktree: Path,
    scripts: Path,
    env: dict,
    ref: str,
    log: Path,
    timeout: float | None,
    *,
    tools_root: Path | None = None,
) -> tuple[Path, dict | None]:
    """Compile ``lint-env-driver`` and ``audit-driver`` with the pinned ``build-lint-driver.sh`` and
    ``build-audit-driver.sh``, in the sandbox; reused while pin, toolchain and manifest are unchanged.

    With ``tools_root`` (the checks' verifier, decision 200) they live in ``tools_root/drivers/<key>``,
    outside every candidate-writable directory: built in a scratch directory that is the build's only
    writable bind besides the worktree's ``.lake``, with ``scripts`` read-only, then moved into place,
    and never written again. Without it (the agent's advisory targeted lint) they stay in the worktree."""
    key = _driver_key(worktree, ref)
    if tools_root is None:
        drivers = worktree / WORK_DIR / "drivers"
        stamp = drivers / "key"
        if stamp.is_file() and stamp.read_text() == key and all(os.access(drivers / e, os.X_OK) for e in DRIVER_EXES):
            return drivers, None
        shutil.rmtree(drivers, ignore_errors=True)
        drivers.mkdir(parents=True)
        # `check` materializes the scripts in its host-only verifier directory, outside the worktree:
        # without the bind the sandbox cannot see them (bash exits 127). The targeted lint keeps them
        # in the worktree, which the sandbox already shows.
        outside = not scripts.resolve().is_relative_to(worktree.resolve())
        run = _sandboxed(
            ["bash", "-c", DRIVER_SCRIPT, "build-drivers", scripts, worktree, drivers],
            worktree,
            env,
            None,
            log,
            timeout,
            ro_binds=(scripts,) if outside else (),
        )
        if run["rc"] != 0 or not all(os.access(drivers / e, os.X_OK) for e in DRIVER_EXES):
            raise Unavailable(f"building the audit and lint drivers exited {run['rc']}: {_tail(run['output'])}")
        stamp.write_text(key)
        return drivers, {k: v for k, v in run.items() if k != "output"}
    dest = tools_root / DRIVERS_DIR / key

    def regular(directory: Path) -> bool:
        """Every driver is a regular executable file, not a link (which could lead into the worktree)."""
        return all(
            (directory / e).is_file() and not (directory / e).is_symlink() and os.access(directory / e, os.X_OK)
            for e in DRIVER_EXES
        )

    if regular(dest):
        return dest, None
    dest.parent.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix=f".{key[:12]}-", dir=dest.parent))
    try:
        run = _sandboxed(
            ["bash", "-c", DRIVER_SCRIPT, "build-drivers", scripts, worktree, scratch],
            worktree,
            pool_free(env),
            None,
            log,
            timeout,
            ro_binds=(scripts,),
            rw_binds=(scratch,),
        )
        if run["rc"] != 0 or not regular(scratch):
            raise Unavailable(f"building the audit and lint drivers exited {run['rc']}: {_tail(run['output'])}")
        try:
            os.rename(scratch, dest)
        except OSError:
            if not regular(dest):  # another check's rename did not win either
                raise
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return dest, {k: v for k, v in run.items() if k != "output"}


def pool_free(env: dict) -> dict:
    """``env`` without the task's artifact pool, for the verifier's own driver builds (decision 202).

    The drivers are kept under ``tools_root`` and reused by every later batch's checks, but the pool is
    the batch's and candidate code can write it: a driver build that restored an output from it could
    carry one batch's code into every later batch's verifier. Lake's artifact cache is off, so the
    build reads only the pristine root and the read-only seed packages, and no pool is mounted."""
    clean = {k: v for k, v in env.items() if k not in ("LAKE_CACHE_DIR", "LAKE_RESTORE_ARTIFACTS")}
    clean["LAKE_ARTIFACT_CACHE"] = "false"
    return clean


# ----------------------------------------------------------------------------------------------
# The checks


def seal_lint_inputs(worktree: Path, scripts: Path, env: dict, dest: Path, scope_file: Path | None) -> Path | None:
    """``dest``, sealed by the pinned ``lint-env.sh --prepare`` on the host for the whole library or, with
    ``scope_file``, for the changed-only lint of its modules; None when the pin predates ``--prepare``.

    Run before any of the check's sandboxed commands, from the trusted scripts and outside the worktree,
    as pr-build does before candidate code runs: it only lists ``TauCeti/`` and writes text, running no
    Lean. ``dest`` lies in the host-only verifier directory, mounted read-only into the lint."""
    script = scripts / "lint-env.sh"
    if LINT_PREPARE_OPTION not in script.read_text(errors="replace"):
        return None
    run_env = {k: v for k, v in {**os.environ, **env}.items() if k not in ("LINT_ENV_INPUTS", "WATCHDOG_TOOLCHAIN")}
    run_env |= {
        "TAUCETI_PROJECT_ROOT": str(worktree),
        "TAUCETI_TRUSTED_SCRIPTS": str(scripts),
        "LINT_CHANGED_ONLY": "1" if scope_file else "0",
        "LINT_ONLY_MODULES": str(scope_file or ""),
    }
    try:
        proc = _run(["bash", script, LINT_PREPARE_OPTION, dest], cwd=worktree, env=run_env, timeout=600)
    except subprocess.TimeoutExpired as error:
        raise Unavailable(f"sealing the environment lint's inputs: {error}") from error
    if proc.returncode != 0 or not dest.is_dir():
        raise Unavailable(f"sealing the environment lint's inputs: {_tail(proc.stdout + proc.stderr)}")
    return dest


def remove_tree(path: Path) -> None:
    """``shutil.rmtree`` that first makes the directories writable again (the sealed lint inputs are not)."""
    for directory, _, _ in os.walk(path):
        with contextlib.suppress(OSError):
            os.chmod(directory, 0o700)
    shutil.rmtree(path, ignore_errors=True)


def pinned_scripts(worktree: Path, tools_root: Path, verifier: Path, record: dict) -> tuple[Path, str]:
    """The pinned TauCetiTools scripts with the policy files, materialized into ``verifier/scripts``, and
    the pin's exact commit; ``record`` gets the pin, the policy commit and the timings. The pin and policy
    files come from the task's policy commit (`main`), as staging takes them, when the controller named
    one; otherwise, and when it cannot be read, from the worktree. Raises ``Unavailable``."""
    setup_started = time.monotonic()
    source = worktree
    policy_commit = (read_settings(worktree) or {}).get("policy_commit")
    if policy_commit:
        try:
            source = policy_tree(worktree, policy_commit, tools_root)
            record["policy_commit"] = policy_commit
        except Unavailable as error:
            record["policy_error"] = str(error)
    try:
        repo, ref = tools_pin(source)
        record["tools"] = f"{repo}@{ref}"
        checkout = tools_checkout(tools_root, repo, ref)
        ref = checkout.name  # the exact commit, which keys the compiled drivers
        record["tools_commit"] = f"{repo}@{ref}"
        record["tools_seconds"] = round(time.monotonic() - setup_started, 3)
        materialize_started = time.monotonic()
        scripts = materialize(checkout, source, verifier / "scripts")
    finally:
        if source != worktree:
            shutil.rmtree(source, ignore_errors=True)
    record["materialize_seconds"] = round(time.monotonic() - materialize_started, 3)
    return scripts, ref


def source_lint_jobs(worktree: Path, scripts: Path, scope_file: Path | None = None) -> list[tuple]:
    """The style lint and the dot-notation lint, as `_check`'s jobs: both read only the source text (and
    Mathlib's), so they need no build of the candidate. The style lint may build Mathlib's lint-style
    executable, so its build outputs stay writable. With ``scope_file`` (module names, one per line) the
    style lint reads only those modules' files (``lint-style.sh``'s ``LINT_CHANGED_ONLY``); the
    dot-notation lint always reads every file, since a namespace one file owns changes the findings of
    others, and takes 20 to 35 s on tauchonki2."""
    project = {"TAUCETI_PROJECT_ROOT": worktree, "TAUCETI_TRUSTED_SCRIPTS": scripts, "LINT_CHANGED_ONLY": "0"}
    if scope_file is not None:
        project |= {"LINT_CHANGED_ONLY": "1", "LINT_ONLY_MODULES": scope_file}
    dot_notation = [
        "python3",
        scripts / "lint-dot-notation.py",
        "--baseline",
        scripts / "lint-dot-notation-baseline.txt",
    ]
    dot_notation += ["--mathlib-root", ".lake/packages/mathlib/Mathlib", "--source-root", "TauCeti"]
    return [
        ("style_lint", "lint", ["bash", scripts / "lint-style.sh"], project, "lint-style.log", False),
        ("dot_notation", "lint", dot_notation, None, "lint-dot-notation.log", False),
    ]


SESSION_LOG_PREFIX = "session-"  # the session-start lints' logs, beside the checks' own


def source_lints(
    worktree: Path, env: dict, *, tools_root: Path, logdir: Path, timeout: float | None = None, cancel=None
) -> dict:
    """The style and dot-notation lints of the checks, run on the chain as the agent's session starts
    (decision 292, option D), so the agent sees their findings while the build streams rather than after
    its first check run. They need no build, take no lock (the streaming build holds the build lock, and
    the heavy-check lock is for the import-heavy checks) and run in the sandbox with the checks' pinned
    scripts. The record has ``check``'s shape: ``status`` (``passed``, ``failed`` with ``diagnostics``,
    or ``unavailable`` with ``reason``) and one entry per lint. The checks still run both lints.

    Only located findings (a module named) are ``diagnostics``: a lint that failed to run while the build
    streams is no source finding (``errors`` counts them), and the checks run it again. The worktree's own
    build outputs are read-only to both: the style lint may build Mathlib's lint-style executable in the
    packages, but never touches what the streaming build writes. ``cancel`` (an event) stops them."""
    started = time.monotonic()
    record: dict = {"status": "passed", "diagnostics": []}
    verifier_root = tools_root / VERIFIER_DIR
    try:
        verifier_root.mkdir(parents=True, exist_ok=True)
        verifier = Path(tempfile.mkdtemp(prefix="source-lints-", dir=verifier_root))
    except OSError as error:
        return record | {"status": "unavailable", "reason": str(error)}
    try:
        try:
            scripts, _ = pinned_scripts(worktree, tools_root, verifier, record)
        except (Unavailable, OSError, subprocess.SubprocessError) as error:
            record.update(status="unavailable", reason=str(error), seconds=round(time.monotonic() - started, 1))
            return record
        jobs = source_lint_jobs(worktree, scripts)
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            futures = [
                pool.submit(
                    _sandboxed,
                    argv,
                    worktree,
                    env,
                    extra,
                    logdir / (SESSION_LOG_PREFIX + log),
                    timeout,
                    read_only_root_build=True,
                    ro_binds=(verifier,),
                    cap_jobs=True,
                    cancel=cancel,
                )
                for _, _, argv, extra, log, read_only in jobs
            ]
            runs = {job[0]: future.result() for job, future in zip(jobs, futures, strict=True)}
        for name, kind, _, _, log, _ in jobs:
            found = findings_of(kind, log.removesuffix(".log"), runs[name])
            located = [f for f in found if f.get("module")]
            record[name] = {k: v for k, v in runs[name].items() if k != "output"} | {"findings": len(located)}
            if len(located) < len(found):
                record[name]["errors"] = len(found) - len(located)
            record["diagnostics"] += located
    except (repair_sandbox.SandboxUnavailable, OSError) as error:
        record.update(status="unavailable", reason=str(error), seconds=round(time.monotonic() - started, 1))
        return record
    finally:
        remove_tree(verifier)
    record["status"] = "failed" if record["diagnostics"] else "passed"
    record["seconds"] = round(time.monotonic() - started, 1)
    return record


def changed_modules(worktree: Path, base: str) -> list[str]:
    """``lint-scope.sh``'s module list: the TauCeti modules changed between ``base`` and HEAD (no rename
    detection, deletions left out)."""
    proc = _run(
        ["git", "-C", worktree, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z"]
        + ["--diff-filter=d", base, "HEAD", "--"],
        timeout=120,
    )
    if proc.returncode != 0:
        raise Unavailable(f"the lint scope: git diff {base[:12]} HEAD: {_tail(proc.stderr)}")
    files = [f for f in proc.stdout.split("\0") if MODULE_PATH.match(f)]
    return sorted({f[: -len(".lean")].replace("/", ".") for f in files})


def has_simp_attribute(text: str) -> bool:
    """Whether a line of ``text`` opens an attribute list naming ``simp`` or ``simps`` before it closes.
    Linear in ``text``: each ``]``-delimited stretch of a line is searched once, from its first opener."""
    for line in text.splitlines():
        for stretch in line.split("]"):
            opener = ATTRIBUTE_OPENER.search(stretch)
            if opener and SIMP_WORD.search(stretch, opener.end()):
                return True
    return False


def header_imports(text: str) -> list[str]:
    """The TauCeti modules a Lean file's header imports: its leading ``module``, ``prelude`` and
    ``[public] [meta] import [all] M`` commands, past comments (nested ``/- -/`` and ``--``), up to the
    first other token."""
    found: list[str] = []
    i, n = 0, len(text)
    expect_module = False
    while i < n:
        if text[i].isspace():
            i += 1
        elif text.startswith("--", i):
            end = text.find("\n", i)
            i = n if end < 0 else end + 1
        elif text.startswith("/-", i):
            depth, i = 1, i + 2
            while i < n and depth:
                if text.startswith("/-", i):
                    depth, i = depth + 1, i + 2
                elif text.startswith("-/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
        else:
            j = i
            while j < n and not text[j].isspace() and not text.startswith("--", j) and not text.startswith("/-", j):
                j += 1
            token, i = text[i:j], j
            if expect_module:
                if token == "all":
                    continue
                if PROJECT_MODULE.fullmatch(token):
                    found.append(token)
                expect_module = False
            elif token == "import":
                expect_module = True
            elif token not in ("module", "prelude", "public", "meta"):
                break
    return found


def _simp_seeds(worktree: Path, base: str, changed: set[str], deadline: float) -> list[str]:
    """The ``changed`` modules whose diff since ``base`` adds a line with a simp attribute, reading the
    diff line by line within ``NEIGHBOUR_DIFF_BYTES`` and ``deadline``. Raises ``Unavailable``."""
    argv = ["git", "-C", str(worktree), "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color"]
    argv += ["-U0", "--diff-filter=d", base, "HEAD", "--", "TauCeti"]
    seeds: set[str] = set()
    read = 0
    try:
        with tempfile.TemporaryFile() as stderr, subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=stderr) as proc:
            # A git that stays silent past the deadline is killed, which ends the reads below.
            watchdog = threading.Timer(max(0.0, deadline - time.monotonic()), proc.kill)
            watchdog.daemon = True
            watchdog.start()
            try:
                current = None
                while chunk := proc.stdout.readline(NEIGHBOUR_LINE_BYTES):
                    read += len(chunk)
                    if read > NEIGHBOUR_DIFF_BYTES or time.monotonic() > deadline:
                        raise Unavailable(
                            f"the lint neighbours: the diff since {base[:12]} is over {NEIGHBOUR_DIFF_BYTES} bytes "
                            f"or took over {NEIGHBOUR_SECONDS}s"
                        )
                    line = chunk.decode(errors="replace")
                    if line.startswith("+++ "):
                        path = line[4:].rstrip("\n").removeprefix("b/")
                        current = path[: -len(".lean")].replace("/", ".") if MODULE_PATH.match(path) else None
                    elif current in changed and current not in seeds and line.startswith("+"):
                        if has_simp_attribute(line[1:]):
                            seeds.add(current)
            finally:
                watchdog.cancel()
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
            if time.monotonic() > deadline:
                raise Unavailable(f"the lint neighbours: git diff took over {NEIGHBOUR_SECONDS}s")
            if proc.returncode != 0:
                stderr.seek(0)
                message = _tail(stderr.read(1 << 16).decode(errors="replace"))
                raise Unavailable(f"the lint neighbours: git diff {base[:12]} HEAD: {message}")
    except OSError as error:
        raise Unavailable(f"the lint neighbours: git diff {base[:12]} HEAD: {error}") from None
    return sorted(seeds)


def lint_neighbours(worktree: Path, base: str, modules: list[str], limit: int) -> list[str]:
    """Unchanged TauCeti modules for the early lint to take beside the changed ``modules``: those at most
    ``EARLY_LINT_NEIGHBOUR_DEPTH`` project import steps (through changed modules or not) from a changed
    module whose diff since ``base`` adds a simp attribute, that declare simp lemmas themselves
    (`has_simp_attribute`), nearest first and in name order, at most ``limit``. Reads the checked-out
    sources, at most ``NEIGHBOUR_SOURCE_BYTES`` of each and ``NEIGHBOUR_READ_BYTES`` in all, and keeps only
    their imports and whether they declare simp lemmas; a module without a source is skipped. Raises
    ``Unavailable`` when git fails or a budget, or ``NEIGHBOUR_SECONDS``, runs out."""
    if limit <= 0:
        return []
    deadline = time.monotonic() + NEIGHBOUR_SECONDS
    changed = set(modules)
    seeds = _simp_seeds(worktree, base, changed, deadline)
    facts: dict[str, tuple[list[str], bool] | None] = {}
    budget = [NEIGHBOUR_READ_BYTES]

    def fact(module: str) -> tuple[list[str], bool] | None:
        """The module's header imports and whether it declares simp lemmas, or None without a source."""
        if module not in facts:
            if time.monotonic() > deadline:
                raise Unavailable(f"the lint neighbours took longer than {NEIGHBOUR_SECONDS}s")
            path = worktree / (module.replace(".", "/") + ".lean")
            facts[module] = None
            try:
                if path.is_file() and not path.is_symlink():
                    with path.open("rb") as handle:
                        data = handle.read(min(NEIGHBOUR_SOURCE_BYTES, budget[0] + 1))
                    budget[0] -= len(data)
                    if budget[0] < 0:
                        raise Unavailable(f"the lint neighbours read over {NEIGHBOUR_READ_BYTES} bytes")
                    text = data.decode(errors="replace")
                    facts[module] = (header_imports(text), has_simp_attribute(text))
            except OSError:
                pass
        return facts[module]

    found: list[str] = []
    seen = set(seeds)
    frontier = seeds
    for _ in range(EARLY_LINT_NEIGHBOUR_DEPTH):
        step: set[str] = set()
        for module in frontier:
            for imported in (fact(module) or ([], False))[0]:
                if imported not in seen:
                    seen.add(imported)
                    step.add(imported)
        frontier = []
        for module in sorted(step):
            known = fact(module)
            if known is None:
                continue
            frontier.append(module)
            if module not in changed and known[1]:
                found.append(module)
                if len(found) >= limit:
                    return found
    return found


def findings_of(kind: str, name: str, run: dict) -> list[dict]:
    """The ``kind`` findings ``diagnostics.parse_log`` reads from a check's output (with the style lint's
    header findings); a nonzero exit with none is one finding carrying the output's tail."""
    lines = run["output"].splitlines()
    found = [d for d in diagnostics.parse_log(lines) if d["kind"] == kind]
    if name == "lint-style":
        found += diagnostics.header_style_findings(lines, failed=run["rc"] != 0)
    if run["rc"] != 0 and not found:
        found = [{"kind": kind, "module": "", "message": f"{name} exited {run['rc']}:\n{_tail(run['output'])}"}]
    return found


def driver_failure(run: dict, findings: list[dict]) -> bool:
    """Whether an environment-lint run ended in ``lint-env.sh``'s driver failure with no finding that
    names a module (such as the docstring-scan driver failing to compile its module list)."""
    if run["rc"] == 0 or any(f.get("module") for f in findings):
        return False
    return any(DRIVER_FAILURE in line for line in run["output"].splitlines())


def nolint_findings(output: str) -> list[dict]:
    """The `@[nolint]` ratchet's findings in an environment-lint run's output: one per unaccounted
    application it lists (``module`` empty, since the script names none), or its fail line alone when it
    lists none; empty when the ratchet did not fail."""
    lines = [line.rstrip("\r") for line in output.splitlines()]
    if not any(line.startswith(NOLINT_RATCHET_FAILURE) for line in lines):
        return []
    found: list[dict] = []
    listing = False
    for line in lines:
        if line.startswith(NOLINT_RATCHET_HEADER):
            listing = True
            continue
        pair = NOLINT_RATCHET_PAIR.match(line) if listing else None
        if pair is None:
            listing = False
            continue
        message = (
            f"`@[nolint {pair.group(1)}]` on `{pair.group(2)}` is not in the pinned lint-nolints-allowlist.txt, "
            "which changes only by a human-reviewed PR: remove the attribute and fix what it silenced "
            "(`check-findings` cannot check this and exits 2 for it: return once the attribute is gone, and the "
            "worker's lint checks it)"
        )
        found.append({"kind": "lint", "module": "", "message": message})
    return found or [
        {
            "kind": "lint",
            "module": "",
            "message": next(line for line in lines if line.startswith(NOLINT_RATCHET_FAILURE)),
        }
    ]


def check(
    worktree: Path,
    env: dict,
    *,
    base: str,
    tools_root: Path,
    logdir: Path,
    lake: tuple[str, ...] = ("lake",),
    timeout: float | None = None,
    cancel=None,
    priority: bool = False,
    full: bool = True,
    critical: bool = False,
) -> dict:
    """Staging's checks over the environment already built in ``worktree``, all at once; the caller
    holds the build lock. These are the audit driver (import, duplicates, axioms), the module-system
    check, the environment lint, the style lint and the dot-notation lint. The environment lint covers
    the modules changed since ``base`` first and the whole library once nothing else is found, so
    ``lint.scope`` is ``changed`` only on a failed round. Without ``full`` (a ``prepare`` task, decision
    395 C) the audit's whole-library steps are left to the head's CI: the audit driver runs only its
    whole-library duplicate-declaration check (``--duplicates-only``), and the record's ``full`` is false.
    The environment lint is the same either way: the whole-library lint is the only one that sees a new
    simp lemma or instance break an unchanged declaration's ``simpNF``, which failed 4 of 7 first staging
    runs from prepares that had only the changed-module lint (batches 1773, 1782, 1790 and 1792). With
    more changed modules than the changed-only driver takes (`CHANGED_LINT_MODULE_LIMIT`), the
    whole-library lint runs in its place (decision 410 A) and ``lint.scope`` is ``full``. Without
    ``full``, a lint that fails in its own driver naming no module, or whose whole-library inputs cannot
    be sealed, leaves the lint to CI rather than the other checks unavailable. ``status`` is ``passed``,
    ``failed``
    (``diagnostics`` lists every check's findings in the controller's shape) or ``unavailable``
    (``reason``). ``cancel``, an event, ends a wait for the host-wide heavy-check lock (`heavy_lock`),
    or stops the running checks, with ``unavailable`` and ``cancelled`` set: the task is stopped or its
    claim lost, so nobody reads their result. ``priority`` is `heavy_lock`'s: without it the check
    releases the lock to a waiting priority task before the whole-library lint, then waits for it again.
    ``critical`` (the critical prepare, ``repair_task.pre_rebased``) runs the whole-library lint's shards
    at ``CRITICAL_LINT_THREADS`` threads each."""
    verifier_root = tools_root / VERIFIER_DIR
    verifier_root.mkdir(parents=True, exist_ok=True)
    verifier = Path(tempfile.mkdtemp(prefix="check-", dir=verifier_root))
    try:
        return _check(
            worktree,
            env,
            base=base,
            tools_root=tools_root,
            logdir=logdir,
            lake=lake,
            timeout=timeout,
            verifier=verifier,
            cancel=cancel,
            priority=priority,
            full=full,
            critical=critical,
        )
    finally:
        remove_tree(verifier)


def _check(
    worktree: Path,
    env: dict,
    *,
    base: str,
    tools_root: Path,
    logdir: Path,
    lake: tuple[str, ...],
    timeout: float | None,
    verifier: Path,
    cancel=None,
    priority: bool = False,
    full: bool = True,
    critical: bool = False,
) -> dict:
    """`check`, with ``verifier`` the host-only directory for this check's scripts and scope files."""
    started = time.monotonic()
    record: dict = {"status": "passed", "diagnostics": [], "full": full}
    work = worktree / WORK_DIR
    # The phase markers (and, without shared packages, the drivers) stay under `.lake`, which candidate code
    # can write. A link it left in place of the directory is removed rather than followed.
    if work.is_symlink():
        work.unlink()
    work.mkdir(parents=True, exist_ok=True)
    record["sandbox"] = not repair_sandbox.disabled(env)
    try:
        scripts, ref = pinned_scripts(worktree, tools_root, verifier, record)
        # The first lint covers the changed modules (staging's PR preflight scope). It misses findings
        # in unchanged declarations, such as a new simp lemma breaking an old one's simp normal form,
        # so a round that finds nothing ends with the whole-library lint below.
        try:
            modules = changed_modules(worktree, base)
        except (Unavailable, OSError, subprocess.SubprocessError):
            modules = None
        module_limit_hit = modules is not None and len(modules) > CHANGED_LINT_MODULE_LIMIT
        if module_limit_hit:
            # Too many for the changed-only driver: the whole-library lint (CI's own scope) covers them,
            # in a prepare too (decision 410 A), which otherwise would run no environment lint at all.
            record["changed_lint"] = {"skipped": "module_limit", "modules": len(modules)}
            modules = None
        # The environment lint ends with the whole library in every task, a prepare's too, as staging's
        # does; only the audit's scope follows ``full``.
        lint_full = True
        lint_skipped = None
        scope_file = None
        if modules is not None:
            scope_file = verifier / "lint-modules.txt"
            scope_file.write_text("".join(m + "\n" for m in modules))
        # Sealed before any of this check's sandboxed commands run (TauCetiTools #377, as pr-build does).
        sealing_started = time.monotonic()
        # Without the whole-library lint only the changed-only lint's inputs are needed.
        full_inputs = None
        if lint_full:
            try:
                full_inputs = seal_lint_inputs(worktree, scripts, env, verifier / "lint-inputs-full", None)
            except Unavailable as error:
                if full:
                    raise
                # Without the whole-library checks: keep the other checks, with the changed-only lint when
                # there is one, and leave the whole-library lint to CI rather than make every check unavailable.
                record["lint_inputs_unavailable"] = str(error)
                lint_full = False
                lint_skipped = "lint_inputs_unavailable"
        environment_lint = lint_full or modules is not None
        changed_inputs = (
            seal_lint_inputs(worktree, scripts, env, verifier / "lint-inputs-changed", scope_file)
            if scope_file is not None and (full_inputs is not None or not lint_full)
            else None
        )
        record["lint_inputs_sealed"] = (full_inputs if lint_full else changed_inputs) is not None
        record["lint_inputs_seconds"] = round(time.monotonic() - sealing_started, 3)
        drivers_started = time.monotonic()
        pristine = pristine_driver_root(worktree, tools_root, ref, env)
        if pristine is None:
            # The worktree has no shared read-only packages: build as before, and say the verifier is not isolated.
            drivers, built = build_drivers(worktree, scripts, env, ref, logdir / "audit-drivers.log", timeout)
            record["drivers_isolated"] = False
        else:
            drivers, built = build_drivers(
                pristine, scripts, env, ref, logdir / "audit-drivers.log", timeout, tools_root=tools_root
            )
            record["drivers_isolated"] = True
        record["drivers_seconds"] = round(time.monotonic() - drivers_started, 3)
        if built:
            record["drivers"] = built
    except (Unavailable, repair_sandbox.SandboxUnavailable, OSError) as error:
        record.update(status="unavailable", reason=str(error), seconds=round(time.monotonic() - started, 1))
        return record
    from tauceti_queue import repair_publish

    publication = repair_publish.start_early(worktree, env)
    if publication is not None:
        record["publication"] = publication
    phases_path = work / "audit-phases.tsv"
    phase_record = logdir / ("audit-phases-" + str(time.time_ns()) + ".tsv")
    with contextlib.suppress(OSError):
        phases_path.unlink(missing_ok=True)
        logdir.mkdir(parents=True, exist_ok=True)
        phase_record.touch(exist_ok=False)
        # The driver can write only inside .lake. A hardlink preserves its phase
        # markers in task logs even if the parent/helper is killed mid-audit.
        os.link(phase_record, phases_path)
    record["audit_phases_file"] = str(phase_record)
    # `lake env` puts the worktree's build directories first on PATH, which the candidate can write: name the
    # trusted executables by absolute path, as staging's sandbox-build.sh does with `timeout`.
    timeout_exe = shutil.which("timeout") or "timeout"
    lean_exe = toolchain_executable(worktree, env, "lean")
    # Inside the sandbox only the read-only system roots are where the host has them.
    system = os.path.isabs(timeout_exe) and any(
        Path(timeout_exe).is_relative_to(root) for root in repair_sandbox.SYSTEM_ROOTS
    )
    if not system or lean_exe is None:
        record["verifier_isolated_reason"] = "the trusted timeout or lean executable could not be resolved"
    audit_argv = [*lake, "env", timeout_exe, "--signal=TERM", "--kill-after=30", f"{AUDIT_TIMEOUT_SECONDS}s"]
    project = {"TAUCETI_PROJECT_ROOT": worktree, "TAUCETI_TRUSTED_SCRIPTS": scripts, "LINT_CHANGED_ONLY": "0"}
    full_lint_env = {
        **project,
        "LINT_DRIVER_EXE": drivers / "lint-env-driver",
        "LINT_ONLY_MODULES": "",
        "LINT_SHARDS": "1" if repair_sandbox.disabled() else LINT_SHARDS,
        "TAUCETI_LINT_PROFILE": env.get("TAUCETI_LINT_PROFILE", "0"),
        **({"LINT_ENV_INPUTS": full_inputs} if full_inputs is not None else {}),
        # lint-env.sh's threads per shard (its default 16).
        **({"LEAN_NUM_THREADS": str(CRITICAL_LINT_THREADS)} if critical else {}),
    }
    lint_env = full_lint_env
    if scope_file is not None:
        lint_env = {**full_lint_env, "LINT_ONLY_MODULES": scope_file, "LINT_CHANGED_ONLY": "1"}
        lint_env.pop("LINT_ENV_INPUTS", None)
        lint_env.pop("LEAN_NUM_THREADS", None)  # the changed-only lint keeps lint-env.sh's default
        if changed_inputs is not None:
            lint_env["LINT_ENV_INPUTS"] = changed_inputs
    # (record key, finding kind, argv, sandbox environment, log, build outputs read-only).
    jobs = [
        (
            "audit",
            "audit",
            # Without the whole-library checks only the duplicate-declaration check, which two members
            # declaring one name in different modules fails although each compiles (batch 1514).
            [*audit_argv, drivers / "audit-driver", *([] if full else ["--duplicates-only"])],
            {"AUDIT_PHASES_FILE": phases_path},
            "audit.log",
            True,
        ),
        *(
            [("lint", "lint", ["bash", scripts / "lint-env.sh"], lint_env, "lint-env.log", True)]
            if environment_lint
            else []
        ),
        (
            "module_system",
            "audit",
            [*lake, "env", lean_exe or "lean", "--run", scripts / "ModuleSystem.lean"],
            None,
            "module-system.log",
            True,
        ),
        *source_lint_jobs(worktree, scripts),
    ]
    # The whole-library docstring scan joins the first stage when that stage's lint is the changed-only
    # one (with the whole-library lint there, its own scan already runs in it). Measured on chungus2 over
    # TauCeti main (2 Dec 2026, 53,511 modules): 29.5 GB peak RSS, of which under 1 GB is anonymous memory;
    # the rest is the mapped build outputs: page cache, shared with every check that maps the same files and
    # reclaimable. So it adds about 1 GB of committed memory to the stage, which stays below the
    # whole-library lint's peak.
    docscan_dir = None
    if (
        lint_full
        and scope_file is not None
        and full_inputs is not None
        and DOCSCAN_OPTION in (scripts / "lint-env.sh").read_text(errors="replace")
    ):
        docscan_dir = verifier / DOCSCAN_DIR
        docscan_dir.mkdir()
    docscan_reused = False
    lint_driver_failed = False
    # The audit and the lints together, then the whole-library lint: one worker on the host at a time.
    try:
        with heavy_lock(env, record, logdir, cancel, priority=priority) as held:
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(jobs) + 1) as pool:
                futures = [
                    pool.submit(
                        _sandboxed,
                        argv,
                        worktree,
                        env,
                        extra,
                        logdir / log,
                        timeout,
                        read_only_build=read_only,
                        ro_binds=(verifier, drivers),
                        cap_jobs=False,
                        cancel=cancel,
                    )
                    for _, _, argv, extra, log, read_only in jobs
                ]
                docscan_future = None
                if docscan_dir is not None:
                    docscan_future = pool.submit(
                        _sandboxed,
                        ["bash", scripts / "lint-env.sh", DOCSCAN_OPTION],
                        worktree,
                        env,
                        # At the default width: it runs beside the first stage's other checks.
                        {
                            **{k: v for k, v in full_lint_env.items() if k != "LEAN_NUM_THREADS"},
                            "LINT_DOCSCAN_SAVE": docscan_dir / DOCSCAN_FILE,
                        },
                        logdir / "lint-env-docscan.log",
                        timeout,
                        read_only_build=True,
                        ro_binds=(verifier, drivers),
                        rw_binds=(docscan_dir,),
                        cap_jobs=False,
                        pipe_output=True,
                        cancel=cancel,
                    )
                runs = {job[0]: future.result() for job, future in zip(jobs, futures, strict=True)}
                if docscan_future is not None:
                    runs["docscan"] = docscan_future.result()
            _stop_if_cancelled(cancel)
            # Read the markers through the host-only hard link in the log directory, never through the path under
            # `.lake`: candidate code could have replaced that with a link to any host file meanwhile.
            record["audit_phases"] = audit_phases(phase_record, runs["audit"])
            with contextlib.suppress(OSError):
                shutil.copyfile(phase_record, logdir / "audit-phases.tsv")
            found = {name: findings_of(kind, log.removesuffix(".log"), runs[name]) for name, kind, _, _, log, _ in jobs}
            if "docscan" in runs:
                found["docscan"] = findings_of("lint", "lint-env", runs["docscan"])
                if driver_failure(runs["docscan"], found["docscan"]):
                    # The scan's own driver failed, naming no module: nothing for a repair to fix, and the
                    # whole-library lint that follows scans again rather than reuse it.
                    found["docscan"] = []
                    record["docscan_driver_failure"] = True
            scope = "full" if lint_full else "changed" if environment_lint else "none"
            # The whole-library lint follows a changed-only first stage, and replaces it after a driver failure.
            followed = modules is not None and lint_full
            if not full and environment_lint and not followed and driver_failure(runs["lint"], found["lint"]):
                # Without the whole-library checks, a lint run that failed in its own driver, naming no
                # module, leaves the lint to CI: nothing here for a repair to fix.
                if modules is None:
                    lint_driver_failed = True
                else:
                    record["changed_lint"] = {k: v for k, v in runs["lint"].items() if k != "output"} | {
                        "modules": len(modules),
                        "skipped": "driver_failure",
                    }
                found["lint"] = []
                scope = "none"
            if followed:
                scope = "changed"
                # A changed-only run that failed in its own driver, naming no module, gives the repair
                # nothing to fix; the whole-library lint replaces it whatever the other checks found.
                driver_failed = driver_failure(runs["lint"], found["lint"])
                if driver_failed or not any(found.values()):
                    record["changed_lint"] = {k: v for k, v in runs["lint"].items() if k != "output"} | {
                        "modules": len(modules)
                    }
                    if driver_failed:
                        record["changed_lint"]["skipped"] = "driver_failure"
                    reuse, refused = sealed_docscan(verifier, runs.get("docscan"))
                    if refused:
                        record["docscan_not_reused"] = refused
                    # A task on the critical path waiting for the lock runs its checks before this one's
                    # whole-library lint (`HeavyLock.yield_to_priority`).
                    held.yield_to_priority("the whole-library lint")
                    runs["lint"] = _sandboxed(
                        ["bash", scripts / "lint-env.sh"],
                        worktree,
                        env,
                        {**full_lint_env, **reuse},
                        logdir / "lint-env.log",
                        timeout,
                        read_only_build=True,
                        ro_binds=(verifier, drivers),
                        cap_jobs=False,
                        cancel=cancel,
                    )
                    _stop_if_cancelled(cancel)
                    found["lint"] = findings_of("lint", "lint-env", runs["lint"])
                    docscan_reused = bool(reuse)
                    if reuse and docscan_rejected(runs["lint"], found["lint"]):
                        # The saved scan did not validate: scan again rather than report a check of our own.
                        record["docscan_reuse_failed"] = {k: v for k, v in runs["lint"].items() if k != "output"}
                        runs["lint"] = _sandboxed(
                            ["bash", scripts / "lint-env.sh"],
                            worktree,
                            env,
                            full_lint_env,
                            logdir / "lint-env.log",
                            timeout,
                            read_only_build=True,
                            ro_binds=(verifier, drivers),
                            cap_jobs=False,
                            cancel=cancel,
                        )
                        _stop_if_cancelled(cancel)
                        found["lint"] = findings_of("lint", "lint-env", runs["lint"])
                        docscan_reused = False
                    scope = "full"
                    if not full and driver_failure(runs["lint"], found["lint"]):
                        # As over the limit: a prepare leaves a whole-library driver failure to CI.
                        found["lint"] = []
                        lint_driver_failed = True
                        scope = "none"
    except Cancelled as error:  # while waiting for the lock, or once a running check was stopped
        record.update(
            status="unavailable", reason=str(error), cancelled=True, seconds=round(time.monotonic() - started, 1)
        )
        return record
    if "docscan" in runs:
        # A docstring finding in a changed module is in both lints' reports: keep the environment lint's.
        known = {(f.get("linter"), f.get("declaration")) for f in found["lint"] if f.get("declaration")}
        found["docscan"] = [
            f for f in found["docscan"] if not f.get("declaration") or (f.get("linter"), f["declaration"]) not in known
        ]
    for name in [job[0] for job in jobs] + (["docscan"] if "docscan" in runs else []):
        record[name] = {k: v for k, v in runs[name].items() if k != "output"} | {"findings": len(found[name])}
        record["diagnostics"] += found[name]
    if not environment_lint:
        record["lint"] = {"findings": 0, "skipped": lint_skipped}
    record["lint"]["scope"] = scope
    if critical and scope == "full":
        record["lint"]["threads"] = CRITICAL_LINT_THREADS  # each shard's, through LEAN_NUM_THREADS
    if lint_driver_failed:
        record["lint"]["skipped"] = "driver_failure"
    if "docscan" in runs:
        record["lint"]["docscan_reused"] = docscan_reused
    # The scripts, scope files, sealed lint inputs and drivers lived outside the worktree and were mounted
    # read-only into every check (decision 200); without the sandbox nothing kept the candidate's code away
    # from them.
    record["verifier_isolated"] = (
        record["sandbox"]
        and record.get("drivers_isolated") is True
        and record.get("lint_inputs_sealed") is True
        and "verifier_isolated_reason" not in record
    )
    record["status"] = "failed" if record["diagnostics"] else "passed"
    record["seconds"] = round(time.monotonic() - started, 1)
    with contextlib.suppress(OSError):
        (logdir / "checks-timing.json").write_text(
            json.dumps({k: v for k, v in record.items() if k != "diagnostics"}, indent=2) + "\n"
        )
    return record


def _stop_if_cancelled(cancel) -> None:
    """`Cancelled` once ``cancel`` is set: `_sandboxed` stopped the checks running then (rc 124), and their
    result must not read as a timeout finding."""
    if cancel is not None and cancel.is_set():
        _say("stopped the heavy checks: the task was cancelled")
        raise Cancelled("cancelled while running the heavy checks")


def lint_env_imports_all(scripts: Path) -> bool:
    """Whether the pinned ``lint-env.sh`` takes ``LINT_IMPORT_ALL`` (TauCetiTools #457); an older one ignores it."""
    try:
        return IMPORT_ALL_VARIABLE in (scripts / "lint-env.sh").read_text(errors="replace")
    except OSError:
        return False


def _start_early_source_lints(
    worktree: Path, env: dict, scripts: Path, verifier: Path, modules: list[str], logdir: Path, cancel
):
    """Start the style lint (on ``modules``) and the dot-notation lint for `early_lint`, as `source_lints`
    runs them: ``(pool, [(job, future), ...])``."""
    scope_file = verifier / "style-modules.txt"
    scope_file.write_text("".join(m + "\n" for m in modules))
    jobs = source_lint_jobs(worktree, scripts, scope_file)
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=len(jobs), thread_name_prefix="early-source-lint")
    futures = []
    try:
        for job in jobs:
            future = pool.submit(
                _sandboxed,
                job[2],
                worktree,
                env,
                job[3],
                logdir / (EARLY_LOG_PREFIX + job[4]),
                EARLY_SOURCE_LINT_TIMEOUT_SECONDS,
                read_only_root_build=True,
                ro_binds=(verifier,),
                cap_jobs=True,
                cancel=cancel,
            )
            futures.append((job, future))
    except BaseException:
        pool.shutdown(wait=True)  # a lint already started still reads the verifier the caller removes
        raise
    return pool, futures


def _finish_early_source_lints(started, record: dict, cancel=None) -> tuple[list[dict], list[str]]:
    """Wait for `_start_early_source_lints`'s lints and add their records (``style_lint``, ``dot_notation``)
    to ``record``: their located findings and the reasons of those that gave no verdict."""
    pool, futures = started
    located: list[dict] = []
    reasons: list[str] = []
    try:
        for (name, kind, _, _, log, _), future in futures:
            try:
                run = future.result()
                found = findings_of(kind, log.removesuffix(".log"), run)
            except Exception as error:  # fail open, as the early checks do
                record[name] = {"status": "unavailable", "reason": f"{type(error).__name__}: {error}"}
                reasons.append(f"{name}: {record[name]['reason']}")
                continue
            mine = [f for f in found if f.get("module")]
            part = {k: v for k, v in run.items() if k != "output"} | {"status": "passed", "findings": len(mine)}
            if cancel is not None and cancel.is_set():
                part.update(status="unavailable", reason="cancelled", findings=0)
                mine = []
            elif run["rc"] == 124:
                part.update(status="unavailable", reason=f"did not finish within {EARLY_SOURCE_LINT_TIMEOUT_SECONDS}s")
            elif mine:
                part["status"] = "failed"
                located += mine
            elif run["rc"] != 0:
                part.update(
                    status="unavailable", reason=f"{log.removesuffix('.log')} exited {run['rc']} naming no module"
                )
            record[name] = part
            if part["status"] == "unavailable":
                reasons.append(f"{name}: {part['reason']}")
    finally:
        pool.shutdown(wait=True)
    return located, reasons


def early_lint(
    worktree: Path,
    env: dict,
    *,
    base: str,
    tools_root: Path,
    logdir: Path,
    lake: tuple[str, ...] = ("lake",),
    timeout: float | None = None,
    cancel=None,
    priority: bool = False,
) -> dict:
    """Two quick checks on the environment already built in ``worktree`` (the caller holds the build
    lock), run together before the audit so their findings reach the agent minutes sooner:

    - the environment lint over the modules changed since ``base`` and their `lint_neighbours`
      (`check`'s first-stage lint, widened), with the whole library imported when the pin can
      (`IMPORT_ALL_VARIABLE`): typically ``simpNF``, one member's new simp lemma taking another lemma
      out of simp normal form, or a heartbeat timeout only the whole library's imports cause, which
      compiles. Its record is ``lint``, with ``imported_all`` when the lint said it imported everything
      and gave its verdict;
    - the whole-library duplicate-declaration check (``audit-driver --duplicates-only``, as staging's
      sandbox build runs it): two members declaring one name in different modules compiles, and only the
      audit's joint import of the whole library rejects it (batch 1514, 4 Dec 2026). Its record is
      ``duplicates``;
    - the checks' style lint on the changed modules and their dot-notation lint
      (`EARLY_SOURCE_LINT_TIMEOUT_SECONDS`): the session-start `source_lints` ran before the agent edited
      anything, so these catch its own slips, typically a line over 100 characters. They need no build
      and no lock, so they start first and run even when the lock is busy. Their records are
      ``style_lint`` and ``dot_notation``.

    It is advisory and fails open: a check that cannot give located findings (no changed modules, too
    many, a busy heavy-check lock, a timeout, a driver failure, an error) is ``unavailable`` with a
    ``reason``, and the caller runs `check` as before, whose own lints and audit stay authoritative. The
    lint's `@[nolint]` ratchet failure is the exception: it names declarations but no module
    (`nolint_findings`), and counts as findings.
    ``status`` is ``failed`` when any check has findings naming a module (``diagnostics``), else
    ``passed`` when all passed, else ``unavailable``. ``priority`` is `heavy_lock`'s."""
    started = time.monotonic()
    record: dict = {"status": "passed", "diagnostics": []}
    verifier = None
    reasons: list[str] = []
    located: list[dict] = []
    sources = None
    source_located: list[dict] = []
    try:
        verifier_root = tools_root / VERIFIER_DIR
        verifier_root.mkdir(parents=True, exist_ok=True)
        verifier = Path(tempfile.mkdtemp(prefix="early-lint-", dir=verifier_root))
        # As in `_check`: candidate code can write `.lake`, and the fallback driver build writes under it.
        work = worktree / WORK_DIR
        if work.is_symlink():
            work.unlink()
        work.mkdir(parents=True, exist_ok=True)
        scripts, ref = pinned_scripts(worktree, tools_root, verifier, record)
        lint_env = None
        try:
            modules = changed_modules(worktree, base)
            record["modules"] = len(modules)
            # Also with no changed module: a deletion can change which namespaces the dot-notation lint
            # takes as the project's (the style lint then reads no file).
            sources = _start_early_source_lints(worktree, env, scripts, verifier, modules, logdir, cancel)
            if not modules:
                raise Unavailable("no changed TauCeti modules")
            if len(modules) > CHANGED_LINT_MODULE_LIMIT:
                raise Unavailable(f"{len(modules)} changed modules, more than the changed-only driver takes")
            try:
                neighbours = lint_neighbours(worktree, base, modules, CHANGED_LINT_MODULE_LIMIT - len(modules))
            except Unavailable as error:  # the changed modules alone, as before
                neighbours = []
                record["neighbours_error"] = str(error)
            record["neighbour_modules"] = len(neighbours)
            scope_file = verifier / "lint-modules.txt"
            scope_file.write_text("".join(m + "\n" for m in sorted([*modules, *neighbours])))
            sealed = seal_lint_inputs(worktree, scripts, env, verifier / "lint-inputs-changed", scope_file)
            record["lint_inputs_sealed"] = sealed is not None
            import_all = lint_env_imports_all(scripts)
            record["lint_import_all"] = import_all
            lint_env = {
                "TAUCETI_PROJECT_ROOT": worktree,
                "TAUCETI_TRUSTED_SCRIPTS": scripts,
                "LINT_CHANGED_ONLY": "1",
                "LINT_ONLY_MODULES": scope_file,
                **({IMPORT_ALL_VARIABLE: "1"} if import_all else {}),
                "LINT_SHARDS": "1" if repair_sandbox.disabled() else LINT_SHARDS,
                "TAUCETI_LINT_PROFILE": env.get("TAUCETI_LINT_PROFILE", "0"),
                **({"LINT_ENV_INPUTS": sealed} if sealed is not None else {}),
            }
        except Unavailable as error:
            record["lint"] = {"status": "unavailable", "reason": str(error)}
        pristine = pristine_driver_root(worktree, tools_root, ref, env)
        if pristine is None:
            drivers, _ = build_drivers(worktree, scripts, env, ref, logdir / "audit-drivers.log", timeout)
        else:
            drivers, _ = build_drivers(
                pristine, scripts, env, ref, logdir / "audit-drivers.log", timeout, tools_root=tools_root
            )
        jobs = {
            "duplicates": (
                [*lake, "env", drivers / "audit-driver", "--duplicates-only"],
                None,
                logdir / "early-duplicates.log",
            )
        }
        if lint_env is not None:
            lint_env["LINT_DRIVER_EXE"] = drivers / "lint-env-driver"
            jobs["lint"] = (["bash", scripts / "lint-env.sh"], lint_env, logdir / "early-lint-env.log")
        timeouts = {"lint": EARLY_LINT_TIMEOUT_SECONDS, "duplicates": EARLY_DUPLICATES_TIMEOUT_SECONDS}
        with heavy_lock(env, record, logdir, cancel, max_wait=EARLY_LINT_LOCK_WAIT_SECONDS, priority=priority):
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(jobs)) as pool:
                futures = {
                    name: pool.submit(
                        _sandboxed,
                        argv,
                        worktree,
                        env,
                        extra,
                        log,
                        timeouts[name],
                        read_only_build=True,
                        ro_binds=(verifier, drivers),
                        cap_jobs=False,
                        cancel=cancel,
                    )
                    for name, (argv, extra, log) in jobs.items()
                }
                runs = {name: future.result() for name, future in futures.items()}
        for name, run in runs.items():
            kind, label = ("lint", "lint-env") if name == "lint" else ("audit", "audit")
            found = findings_of(kind, label, run)
            mine = [f for f in found if f.get("module")]
            part = {k: v for k, v in run.items() if k != "output"} | {"status": "passed", "findings": len(mine)}
            if run["rc"] == 124:
                part.update(status="unavailable", reason=f"did not finish within {timeouts[name]}s")
            elif name == "lint" and driver_failure(run, found):
                part.update(status="unavailable", reason="the changed-only lint driver failed")
            elif name == "lint" and not mine and (ratchet := nolint_findings(run.get("output") or "")):
                # A changed declaration's unaccounted `@[nolint]` names no module, but the agent can still fix
                # it (task 2282, 10 Dec 2026, was otherwise sent to the full checks with it).
                part.update(status="failed", findings=len(ratchet))
                located += ratchet
            elif run["rc"] != 0 and not mine:
                part.update(status="unavailable", reason=f"{label} exited {run['rc']} naming no module")
            elif mine:
                part["status"] = "failed"
                located += mine
            if name == "lint":
                # The script prints its line before the driver starts: an import that timed out or
                # failed lints nothing, so only a lint that gave its verdict counts as one.
                banner = IMPORTED_ALL.search(run.get("output") or "") is not None
                part["imported_all"] = banner and part["status"] != "unavailable"
            record[name] = part
        for name in ("lint", "duplicates"):
            if record.get(name, {}).get("status") == "unavailable":
                reasons.append(f"{name}: {record[name]['reason']}")
    except Exception as error:  # fail open: the full checks follow either way
        located, reasons = [], [f"{type(error).__name__}: {error}"]
    finally:
        try:
            if sources is not None:  # before the verifier holding their scripts goes
                source_located, source_reasons = _finish_early_source_lints(sources, record, cancel)
                reasons += source_reasons
        finally:
            if verifier is not None:
                remove_tree(verifier)
    record["diagnostics"] = located + source_located
    record["status"] = "failed" if record["diagnostics"] else "unavailable" if reasons else "passed"
    if reasons:
        record["reason"] = "; ".join(reasons)
    record["findings"] = len(record["diagnostics"])
    record["seconds"] = round(time.monotonic() - started, 1)
    return record


def sealed_docscan(verifier: Path, run: dict | None) -> tuple[dict, str | None]:
    """``({"LINT_DOCSCAN_RESULT": file}, None)`` for the whole-library lint when the first stage's docstring
    scan passed and its saved output matches the one digest line its piped output printed: ``file`` is a
    read-only copy in a directory made now, after the scan's job (the only one that could write the save)
    ended. Else ``({}, reason)``, and ``reason`` None when there was no scan to reuse."""
    if run is None:
        return {}, None
    if run["rc"] != 0:
        return {}, "scan_failed"
    digests = DOCSCAN_DIGEST.findall(run.get("output") or "")
    if len(digests) != 1:
        return {}, f"digest_lines:{len(digests)}"
    try:
        fd = os.open(verifier / DOCSCAN_DIR / DOCSCAN_FILE, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as handle:
            data = handle.read()
    except OSError:
        return {}, "unreadable"
    if hashlib.sha256(data).hexdigest() != digests[0]:
        return {}, "digest_mismatch"
    sealed = verifier / DOCSCAN_SEALED_DIR
    try:
        sealed.mkdir()
        (sealed / DOCSCAN_FILE).write_bytes(data)
        os.chmod(sealed / DOCSCAN_FILE, 0o444)
        os.chmod(sealed, 0o555)
    except OSError:
        return {}, "unwritable"
    return {"LINT_DOCSCAN_RESULT": sealed / DOCSCAN_FILE}, None


def docscan_rejected(run: dict, findings: list[dict]) -> bool:
    """Whether a whole-library lint given a saved docstring scan failed on that scan, not on the library."""
    return run["rc"] != 0 and any(DOCSCAN_REJECTED in line for line in run["output"].splitlines())


def audit_phases(path: Path, run: dict) -> list[dict]:
    """Best-effort wall times from the pinned driver's epoch phase markers.

    Missing or malformed telemetry never changes a verdict. Incomplete runs retain
    their observed intervals, marked incomplete, rather than claiming checks passed.
    """
    events = []
    try:
        for line in path.read_text().splitlines():
            name, stamp = line.split("\t")
            stamp = float(stamp)
            if name not in ("audit-import", "audit-duplicates", "audit-axioms"):
                return []
            if not run["started_at"] <= stamp <= run["finished_at"]:
                continue
            if events and stamp < events[-1][1]:
                return []
            events.append((name, stamp))
    except (OSError, ValueError, KeyError):
        return []
    return [
        {
            "name": name,
            "started_at": stamp,
            "seconds": round((events[index + 1][1] if index + 1 < len(events) else run["finished_at"]) - stamp, 3),
            "complete": index + 1 < len(events) or run["rc"] == 0,
        }
        for index, (name, stamp) in enumerate(events)
    ]


def append_errors(directory: Path, found: list[dict], owner=None) -> None:
    """Append findings to ``directory/errors.jsonl`` as the streaming build writes compiler errors:
    ``kind``, ``module``, ``file``, ``message`` and, with ``owner`` (path to ``{member, commit}``), the
    member whose commit last touched the file."""
    if not found:
        return
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ERRORS_FILE).open("a") as handle:
        for finding in found:
            path = finding.get("path") or ""
            entry = {
                "kind": finding["kind"],
                "module": finding.get("module") or "",
                "file": path,
                "line": finding.get("line_number") or 0,
                "column": 0,
                "message": finding["message"],
            }
            if owner is not None and path:
                entry.update(owner(path))
            handle.write(json.dumps(entry) + "\n")


def verify(
    worktree: Path,
    env: dict,
    *,
    base: str,
    tools_root: Path,
    logdir: Path,
    lake: tuple[str, ...] = ("lake",),
    timeout: float | None = None,
    lock: Path | None = None,
    audits: bool = True,
    early: bool = False,
    cancel=None,
    priority: bool = False,
    full: bool = True,
    critical: bool = False,
) -> dict:
    """The worker's verification: hold the build lock, run the whole-library ``lake build --iofail`` in
    the sandbox and, when it is green and ``audits``, ``check``. ``ok`` is false when the build failed or a
    check reported a finding; ``diagnostics`` are the findings in the controller's shape (compiler errors
    of a failed build, else the checks'), also appended to ``.tauceti-repair/errors.jsonl``.

    With ``early``, `early_lint` runs between the green build and ``check`` (its record is
    ``early_lint``): when it reports findings the verification stops there, without ``check``, with
    ``ok`` false, those findings as ``diagnostics`` and ``stopped`` set to ``early_lint``, so the caller
    can hand them to the agent at once; when ``cancel`` was set meanwhile it stops with ``stopped`` set to
    ``cancelled``. Otherwise ``check`` runs exactly as without it. ``priority`` (a task on the queue's
    critical path, ``repair_task.heavy_check_priority``) goes to both: see `heavy_lock`. ``full`` and
    ``critical`` are `check`'s."""
    started = time.monotonic()
    record: dict = {"ok": True, "diagnostics": []}
    lock = lock or worktree / repair_tools.TOOLS_DIR / repair_tools.LOCK_DIR
    repair_tools.take_lock(lock, log=lambda *a, **k: None)
    try:
        from tauceti_queue import repair_stream_publish
        from tauceti_queue.repair_publish import build_flags

        # Upload each module's archive as the build writes it, so publication after the build has only
        # the map and the last archives left (repair_stream_publish).
        stream = repair_stream_publish.start_for(worktree, env, logdir)
        try:
            build = _sandboxed(
                [*lake, "build", *build_flags(worktree)], worktree, env, None, logdir / "verify-build.log", timeout
            )
        finally:
            if stream is not None:
                record["stream_publication"] = stream.stop()
        record["build"] = {k: v for k, v in build.items() if k != "output"}
        if build["rc"] != 0:
            found = [d for d in diagnostics.parse_log(build["output"].splitlines()) if d["kind"] == "compiler"]
            record["diagnostics"] = found or [
                {
                    "kind": "compiler",
                    "module": "",
                    "message": f"lake build --iofail exited {build['rc']}:\n{_tail(build['output'])}",
                }
            ]
            record["ok"] = False
        elif audits:
            if early:
                found = early_lint(
                    worktree,
                    env,
                    base=base,
                    tools_root=tools_root,
                    logdir=logdir,
                    lake=lake,
                    timeout=timeout,
                    cancel=cancel,
                    priority=priority,
                )
                record["early_lint"] = {k: v for k, v in found.items() if k != "diagnostics"}
                if cancel is not None and cancel.is_set():
                    # Stopped or the claim lost during the early lint: no verdict, and none of the checks.
                    record.update(ok=False, stopped="cancelled")
                elif found["status"] == "failed":
                    # Back to the agent before the audit runs; the caller verifies again afterwards.
                    record.update(ok=False, stopped="early_lint", diagnostics=found["diagnostics"])
            if record.get("stopped") is None:
                checks = check(
                    worktree,
                    env,
                    base=base,
                    tools_root=tools_root,
                    logdir=logdir,
                    lake=lake,
                    timeout=timeout,
                    cancel=cancel,
                    priority=priority,
                    full=full,
                    critical=critical,
                )
                record["checks"] = {k: v for k, v in checks.items() if k != "diagnostics"}
                record["diagnostics"] = checks["diagnostics"]
                record["ok"] = checks["status"] != "failed"
                if checks.get("cancelled"):
                    # Stopped or the claim lost while waiting for the lock or running the checks: no verdict.
                    record.update(ok=False, stopped="cancelled")
        if record["diagnostics"]:
            append_errors(worktree / repair_tools.TOOLS_DIR, record["diagnostics"])
    finally:
        shutil.rmtree(lock, ignore_errors=True)
    record["seconds"] = round(time.monotonic() - started, 1)
    return record


def format_findings(found: list[dict]) -> str:
    return "\n".join(f"{d['kind']} {d.get('path') or d.get('module') or '-'}: {d['message']}" for d in found)


def helper_checks(root: Path) -> int:
    """The checks after a green whole-library build of ``.tauceti-repair/build`` (the caller holds the lock):
    print the findings, append them to ``errors.jsonl`` and return 1 when there are any."""
    settings = read_settings(root)
    if settings is None:
        print("audits: not configured in this worktree (.tauceti-repair/audit.json is missing); skipped", flush=True)
        return 0
    logdir = (
        Path(settings["logdir"]) / ("helper-audit-" + str(time.time_ns()))
        if settings.get("logdir")
        else root / repair_tools.TOOLS_DIR / "audit"
    )
    print(
        "audits: running staging's audit, module-system check and environment, style and dot-notation lints", flush=True
    )
    result = check(
        root,
        dict(os.environ),
        base=settings["base"],
        tools_root=Path(settings["tools_root"]),
        logdir=logdir,
        lake=tuple(settings.get("lake") or ("lake",)),
        priority=settings.get("priority") is True,
        full=settings.get("full") is not False,
        critical=settings.get("critical") is True,
    )
    if result["status"] == "unavailable":
        print(f"audits: could not run ({result['reason']})", flush=True)
        return 0
    if result["status"] == "passed":
        print("audits: passed", flush=True)
        return 0
    append_errors(root / repair_tools.TOOLS_DIR, result["diagnostics"])
    print(
        f"audits: {len(result['diagnostics'])} finding(s), also appended to .tauceti-repair/errors.jsonl:", flush=True
    )
    print(format_findings(result["diagnostics"]), flush=True)
    return 1
