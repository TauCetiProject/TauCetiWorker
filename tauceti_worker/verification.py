"""Synchronous, concurrent local verification with exact-input receipts.

Receipts are evidence of commands run against particular bytes, never a proof of correctness.
A receipt is durable and incomplete before any child starts; SIGKILL cannot turn it into success.
"""

from __future__ import annotations

import contextlib
import contextvars
import fcntl
import hashlib
import json
import os
import platform
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path, PurePosixPath

from . import verification_lazy as lazy
from .config import Die
from .constants import LEAN_ROOT
from .paths import HERE, legacy_data_root
from .processes import owned_process
from .runtime_status import read_json, report_runtime
from .verification_installations import Installations
from .verification_scope import git, local_main, scope, untracked

SCHEMA = "tauceti-verification/v1"
POLICY_VERSION = 7
LOCAL_CHECKERS = ("tauceti-local-axioms", "tauceti-local-lint", "tauceti-local-checks")
HASH_CACHE_LIMIT = 200000
_HASH_CACHE = contextvars.ContextVar("verification_hash_cache", default=None)
LEAN_DIR = LEAN_ROOT.replace(".", "/")
STAGES = ("shim-expiry", "build", "axioms", "module-system", "lint")


# The agent's shell kills a command at its budget (`BASH_MAX_TIMEOUT_MS`, one hour by default) with
# nothing recorded. The verifier stops itself this long before that, so the agent gets an incomplete
# receipt naming the phase it reached instead of a killed command. Outputs already built are kept.
DEADLINE_MARGIN_S = 120.0
# The source watch stats every tracked file and lists the tree: on a 41,000-file checkout under
# load, about a second each time. Rerun every 2 s it kept a core 40% busy for a whole build, so
# the next watch waits at least WATCH_DUTY times the last one's cost (at most WATCH_MAX_S): about
# 1/WATCH_DUTY of a core. The final watch still compares everything before a result is recorded.
WATCH_MIN_S = 2.0
WATCH_MAX_S = 60.0
WATCH_DUTY = 20
# How often a running phase's log is copied to stderr and its exit and deadline are checked.
POLL_S = 0.25
# Preparing a newer base's outputs before the build (refresh_round_cache) takes minutes on a
# loaded host; with less time than this left before the deadline, the build starts at once.
REFRESH_MIN_S = 15 * 60


def own_deadline(environ=None, now=None):
    """The monotonic time this verification stops by, or None without a known budget."""
    environ = os.environ if environ is None else environ
    now = time.monotonic() if now is None else now
    try:
        if environ.get("TAUCETI_VERIFY_DEADLINE_S"):
            return now + float(environ["TAUCETI_VERIFY_DEADLINE_S"])
        if environ.get("BASH_MAX_TIMEOUT_MS"):
            return now + max(60.0, float(environ["BASH_MAX_TIMEOUT_MS"]) / 1000 - DEADLINE_MARGIN_S)
    except ValueError:
        pass
    return None


class Incomplete(Exception):
    def __init__(self, message, *, reason="invalid-input"):
        super().__init__(message)
        self.reason = reason


class _HashCache:
    """Directory-grouped mutable hashes, with per-workspace lazy V1 migration."""

    def __init__(self, state, root=None):
        self.path = state / "verification-hashes-v2.json"
        payload = read_json(self.path)
        self.entries = self.directories(payload)
        self.touched = {}
        self.marker = state / "verification-hash-roots" / f"{digest(str(root.resolve()))}.json" if root else None
        self.imported = bool(self.marker and read_json(self.marker).get("schema") == "tauceti-hash-root/v2")
        self.finished = False
        self.legacy_path = state / "verification-hashes.json"
        self.legacy = {} if self.imported or root is None else None
        self.retained = set()
        self.inventory_depth = 0

    @staticmethod
    def directories(payload):
        data = payload.get("directories", [])
        if payload.get("schema") != "tauceti-verification-hash-cache/v2":
            return {}
        if isinstance(data, dict):
            data = list(data.items())
        if not isinstance(data, list):
            return {}
        return {
            row[0]: dict(row[1])
            for row in data
            if isinstance(row, (list, tuple))
            and len(row) == 2
            and isinstance(row[0], str)
            and Path(row[0]).is_absolute()
            and isinstance(row[1], dict)
        }

    def lookup(self, key, path):
        if not self.inventory_depth:
            self.retained.add(key)
        value = self.entries.get(str(Path(path).parent), {}).get(key)
        if isinstance(value, str) and len(value) == 64:
            self.put(key, path, value)
            return value
        if self.legacy is None:
            self.legacy = read_json(self.legacy_path)
        value = self.legacy.get(key)
        if isinstance(value, str) and len(value) == 64:
            self.put(key, path, value)
            return value
        return None

    def put(self, key, path, value):
        directory = str(Path(path).parent)
        self.entries.setdefault(directory, {})[key] = value
        self.touched.setdefault(directory, {})[key] = value

    def finish_import(self):
        self.finished = True
        if self.legacy is None:
            self.legacy = {}

    def save(self, immutable_roots):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix(".lock").open("a+") as lock:
            # Bounded on purpose: the caller may already hold this lock through another
            # descriptor, and the cache is optional (a failed save is only reported).
            deadline = time.monotonic() + 1
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
            disk = read_json(self.path)
            merged = self.directories(disk)
            direct = disk.get("direct", {})
            direct = direct if isinstance(direct, dict) else {}
            # Merge only used/new keys. A stale snapshot cannot restore pruned inventories.
            # Move touched directories and keys last, ahead of cold history at the bound.
            for directory, values in self.touched.items():
                previous = merged.pop(directory, {})
                for key, value in values.items():
                    previous.pop(key, None)
                    previous[key] = value
                merged[directory] = previous
            remaining = HASH_CACHE_LIMIT
            directories = {}
            retained_direct = {}
            for directory, values in reversed(list(merged.items())):
                compact = any(Path(directory).is_relative_to(root) for root in immutable_roots)
                pinned = direct.get(directory, [])
                pinned = set(value for value in pinned if isinstance(value, str)) if isinstance(pinned, list) else set()
                if compact:
                    pinned.update(self.retained.intersection(values))
                kept = {
                    key: value
                    for key, value in values.items()
                    if isinstance(value, str) and len(value) == 64 and (not compact or key in pinned)
                }
                kept = dict(list(kept.items())[-remaining:]) if remaining else {}
                if kept:
                    directories[directory] = kept
                    remaining -= len(kept)
                    pins = sorted(pinned.intersection(kept))
                    if pins:
                        retained_direct[directory] = pins
            payload = dict(
                schema="tauceti-verification-hash-cache/v2",
                directories=list(reversed(list(directories.items()))),
                direct=retained_direct,
            )
            if payload != disk:
                atomic(self.path, payload)
            if self.finished and self.marker and not self.imported:
                atomic(self.marker, dict(schema="tauceti-hash-root/v2"))
                self.imported = True


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def atomic(path: Path, value: dict) -> None:
    # fsync both the file and its directory: a power loss must not publish partial success.
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".verification-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as out:
            json.dump(value, out, sort_keys=True, ensure_ascii=True)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name)


def machine_key() -> str:
    # Deliberately ignore fleet IDs, worker IDs, checkout paths and HOME.
    for name in ("/proc/sys/kernel/random/boot_id", "/etc/machine-id"):
        try:
            return digest(Path(name).read_text().strip())[:24]
        except OSError:
            pass
    return digest(platform.node())[:24]


def cache_root() -> Path:
    # Share immutable installation identities, never admission to verification work.
    root = Path(
        os.environ.get("TAUCETI_VERIFY_CACHE_DIR") or f"/tmp/tauceti-verification-{os.getuid()}-{machine_key()}"
    )
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError(f"unsafe verification cache directory: {root}")
    return root


def files_under(root: Path):
    if not root.exists():
        return
    # Stock Lake may place generated artifact downloads below its installation.
    # These hash-addressed cache outputs are not compiler/distribution inputs;
    # other workers can populate them while this build is being verified.
    cache = root / "lake/cache" if (root / "bin/lean").is_file() else None
    for directory, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in {".git", ".lake", "__pycache__"} and Path(directory) / d != cache)
        for name in sorted(files + [d for d in dirs if (Path(directory) / d).is_symlink()]):
            # Lake writes these ignored input-file digests while restoring ProofWidgets.
            # Their source JSON files remain inputs; creating/replacing a derived digest
            # must not invalidate an otherwise successful build.
            if Path(directory).parts[-2:] == ("proofwidgets", "widget") and name in {
                "package.json.hash",
                "package-lock.json.hash",
            }:
                continue
            yield Path(directory) / name


def file_record(path: Path) -> dict:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {"kind": "missing"}
    mode = stat.S_IMODE(info.st_mode)
    if path.is_symlink():
        # Follow symlinked inputs too: target changes must invalidate evidence.
        target = os.readlink(path)
        if path.is_file():
            return dict(kind="symlink", mode=mode, target=target, sha256=hash_file(path))
        if path.is_dir():
            return dict(
                kind="symlink-directory",
                mode=mode,
                target=target,
                contents={str(p.relative_to(path)): file_record(p) for p in files_under(path)},
            )
        raise ValueError(f"unreadable source symlink {path}")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"unsupported verification input {path}")
    return dict(kind="file", mode=mode, sha256=hash_file(path))


def hash_file(path: Path) -> str:
    before = path.stat()
    identity = (
        str(path.absolute()),
        before.st_dev,
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
        before.st_ctime_ns,
    )
    key = digest(identity)
    cache = _HASH_CACHE.get()
    cached = cache.lookup(key, identity[0]) if isinstance(cache, _HashCache) else cache.get(key) if cache else None
    if isinstance(cached, str) and len(cached) == 64:
        return cached
    with path.open("rb") as source:
        result = hashlib.file_digest(source, "sha256").hexdigest()
    after = path.stat()
    if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns) != identity[1:]:
        raise Incomplete(f"input changed while fingerprinting: {path}")
    if isinstance(cache, _HashCache):
        cache.put(key, identity[0], result)
    elif cache is not None:
        cache[key] = result
    return result


def installation_file_record(path):
    cache = _HASH_CACHE.get()
    if not isinstance(cache, _HashCache):
        return file_record(path)
    cache.inventory_depth += 1
    try:
        return file_record(path)
    finally:
        cache.inventory_depth -= 1


def source_names(root: Path, base: str) -> set[str]:
    raw = git(root, "ls-files", "--cached", "-z") + git(root, "ls-tree", "-r", "--name-only", "-z", base)
    return {p.decode(errors="surrogateescape") for p in raw.split(b"\0") if p} | untracked(root)


def inventory(root: Path, base: str) -> dict:
    return {name: file_record(root / name) for name in sorted(source_names(root, base))}


def stamps(paths) -> dict:
    result = {}
    for path in paths:
        try:
            s = Path(path).stat()
            link = Path(path).lstat()
            result[str(path)] = (
                s.st_dev,
                s.st_ino,
                s.st_size,
                s.st_mtime_ns,
                s.st_ctime_ns,
                s.st_mode,
                link.st_ino,
                link.st_ctime_ns,
            )
        except FileNotFoundError:
            result[str(path)] = None
    return result


class Verification:
    def __init__(
        self,
        root: Path,
        state: Path,
        *,
        base=None,
        stage="all",
        reuse=True,
        policy="ordinary",
        lint_modules=None,
        lazy_build=False,
    ):
        self.root, self.state = root.resolve(), state.resolve()
        self.base_arg, self.policy = base, policy
        self.lint_modules = lint_modules
        self.lazy_build = lazy_build
        self.lazy = None  # The build phase's plan and, once it has run, its jobs (see prepare_lazy_build)
        self.requested = list(STAGES) if stage == "all" else [stage]
        self.reuse = reuse
        self.deadline = own_deadline()  # From the start of the verification, as the shell counts.
        self.id = uuid.uuid4().hex
        self.directory = self.state / "verification" / self.id
        self.path = self.directory / "receipt.json"
        self.receipt = dict(
            schema=SCHEMA,
            id=self.id,
            status="incomplete",
            started_at=time.time(),
            ended_at=None,
            root=str(self.root),
            requested_phases=self.requested,
            phases={},
            commands=[],
            receipt=str(self.path),
        )
        self.base = ""
        self.watched = {}
        self.static_stamps = {}
        self.static_names = {}
        self.watch_names = set()
        self.dependency_names = None
        self.mutated = False
        self.last_watch = 0.0
        self.watch_interval = WATCH_MIN_S
        self.live_lease = None
        self.installations = Installations(
            self.state,
            digest=digest,
            atomic=atomic,
            read_json=read_json,
            files_under=files_under,
            file_record=installation_file_record,
            stamps=stamps,
            cache_directory=lambda: cache_root() / "installations",
        )

    def save(self):
        atomic(self.path, self.receipt)

    def progress(self, message):
        print(message, file=sys.stderr, flush=True)

    def watch(self):
        if self.watched and time.monotonic() - self.last_watch >= self.watch_interval:
            started = time.monotonic()
            changed = stamps(self.watched) != self.watched or source_names(self.root, self.base) != self.watch_names
            self.last_watch = time.monotonic()
            self.watch_interval = min(WATCH_MAX_S, max(WATCH_MIN_S, WATCH_DUTY * (self.last_watch - started)))
            if changed:
                self.mutated = True
                raise Incomplete("verification inputs mutated during execution")

    def final_watch(self):
        self.last_watch = float("-inf")  # Always, however long the last watch's backoff.
        self.watch()
        self.installations.validate()
        if stamps(self.static_stamps) != self.static_stamps or any(
            {str(p) for p in files_under(root)} != names for root, names in self.static_names.items()
        ):
            raise Incomplete("dependency, toolchain or verifier mutated during verification")

    def command(self, phase, argv, *, env=None, capture=False, idle=None):
        from .verification_resources import defaults

        env = defaults(dict(os.environ if env is None else env))
        self.watch()
        report_runtime("verifying", verification_phase=phase, verification_receipt=str(self.path))
        log = self.directory / f"{len(self.receipt['commands']):03d}-{phase}.log"
        entry = dict(phase=phase, argv=argv, started_at=time.time(), ended_at=None, exit=None, log=str(log))
        self.receipt["commands"].append(entry)
        self.save()
        self.progress(f"{phase}: start {json.dumps(argv)} (log {log})")
        process = None
        command_stack = contextlib.ExitStack()
        stdout_path = log.with_suffix(".stdout")
        offset = 0
        last_output = time.monotonic()
        try:
            with log.open("wb") as output, stdout_path.open("wb") as captured:
                process = command_stack.enter_context(
                    owned_process(
                        argv,
                        cwd=self.root,
                        env=env,
                        stdout=captured if capture else output,
                        stderr=output if capture else subprocess.STDOUT,
                    )
                )
                while process.poll() is None:
                    if self.deadline is not None and time.monotonic() >= self.deadline:
                        raise Incomplete(
                            f"{phase}: stopped at the verification deadline, before the agent's shell budget "
                            "would kill it. Outputs already built are kept: rerun the verify to continue, or "
                            "build the modules you changed directly (`lake build Module`).",
                            reason="deadline",
                        )
                    if idle is not None and time.monotonic() - last_output > idle:
                        raise Incomplete(
                            f"{phase}: no output for {idle:g} s; a download that Lake never abandons looks like this. "
                            "Artifacts already fetched are kept: rerun the verify to continue, or build the "
                            "modules you changed directly (`lake build Module`).",
                            reason="stalled",
                        )
                    if not capture:
                        with log.open("rb") as progress:
                            progress.seek(offset)
                            data = progress.read()
                            offset += len(data)
                            if data:
                                last_output = time.monotonic()
                                decoded = data.decode(errors="replace")
                                print(decoded, file=sys.stderr, end="", flush=True)
                                from .verification_resources import RESOURCE_ERROR, record_wait

                                if RESOURCE_ERROR.search(decoded):
                                    record_wait("build tool could not create threads; host resource exhaustion")
                                    raise Incomplete(
                                        "build tool resource exhaustion; retry after backoff",
                                        reason="resource-pressure",
                                    )
                    self.watch()
                    if capture and time.time() - entry["started_at"] > 300:
                        raise Incomplete(f"{phase}: toolchain probe timed out")
                    time.sleep(POLL_S)
                entry["exit"] = process.returncode
        finally:
            try:
                command_stack.close()
                if process is not None:
                    entry["cleanup"] = "process-group-best-effort"
                    entry["exit"] = process.returncode
            finally:
                entry["ended_at"] = time.time()
                self.save()
        text = log.read_text(errors="replace")
        captured_text = stdout_path.read_text(errors="replace")
        from .verification_resources import RESOURCE_ERROR, record_wait

        if entry["exit"] and RESOURCE_ERROR.search(text):
            record_wait("build tool could not create threads; host resource exhaustion")
            raise Incomplete("build tool resource exhaustion; retry after backoff", reason="resource-pressure")

        if capture:
            entry["stdout_log"] = str(stdout_path)
        # Keep the original audit progress/timing lines verbatim in the receipt and full log.
        entry["audit_timings"] = [
            line
            for line in text.splitlines()
            if any(word in line.lower() for word in ("import", "duplicate", "axiom"))
            and any(word in line.lower() for word in ("ms", "seconds", "timing", "⏱"))
        ]
        if not capture:
            with log.open("rb") as progress:
                progress.seek(offset)
                tail = progress.read().decode(errors="replace")
                if tail:
                    print(tail, file=sys.stderr, end="", flush=True)
        self.progress(f"{phase}: exit {entry['exit']}")
        if entry["exit"]:
            raise subprocess.CalledProcessError(entry["exit"], argv, output=text)
        return (captured_text if capture else text).strip()

    def environment(self):
        return {
            k: digest(v)
            for k, v in os.environ.items()
            if k.startswith(("LEAN", "LAKE", "ELAN", "MATHLIB", "NIX_"))
            or k
            in {
                "PATH",
                "HOME",
                "CC",
                "CXX",
                "AR",
                "LD",
                "CFLAGS",
                "CXXFLAGS",
                "LDFLAGS",
                "LD_LIBRARY_PATH",
                "PYTHONPATH",
                "PYTHONSAFEPATH",
            }
        }

    def tools_inputs(self):
        from . import verification_tools

        config = verification_tools.configuration()
        try:
            return dict(
                root=str(verification_tools.root()),
                files=self.installations.inventory(verification_tools.root()),
                configuration=file_record(config) if config else None,
            )
        except verification_tools.Unavailable as error:
            raise Incomplete(str(error), reason=error.reason) from error

    def validate_inputs(self, inputs, *, full=False):
        self.final_watch()
        if full:
            unchanged = digest(self.inputs()) == digest(inputs)
        else:
            config = os.environ.get("LAKE_CONFIG")
            unchanged = (
                inventory(self.root, self.base) == inputs["sources"]
                and scope(self.root, self.base, self.policy) == inputs["scope"]
                and self.environment() == inputs["environment"]
                and self.tools_inputs() == inputs["tools"]
                and (file_record(Path(config)) if config else None) == inputs["configuration"]
                and (file_record(Path(self.lint_modules)) if self.lint_modules else None) == inputs["lint_modules"]
                and POLICY_VERSION == inputs["policy_version"]
                and {p.name for p in Path(__file__).parent.glob("*.py")}
                == set(inputs["verifier"]) - {"wrapper", *LOCAL_CHECKERS}
            )
        if self.mutated or not unchanged:
            raise Incomplete("verification inputs changed during execution")
        self.final_watch()

    def inputs(self):
        toolchain = {}
        for name in ("lake", "lean", "bash", "python3", "git", "tar"):
            executable = shutil.which(name)
            if executable is None:
                raise Incomplete(f"verification tool missing: {name}", reason="tool-missing")
            toolchain[name] = dict(path=executable, file=file_record(Path(executable)))
        for name in ("cc", "c++", "clang", "ar", "ld"):
            selected = shlex.split(os.environ.get(name.upper(), name))
            if selected and (executable := shutil.which(selected[0])):
                toolchain[name] = dict(path=executable, file=file_record(Path(executable)))
        # Lake can print package diagnostics before the actual version/prefix.
        # Keep raw output in the command logs, but bind only the final result:
        # diagnostics are not inputs, and may change after a successful build.
        for command in (
            ["lake", "--version"],
            ["lake", "env", "lean", "--version"],
            ["lake", "env", "lean", "--print-prefix"],
        ):
            lines = self.command("toolchain", command, capture=True).splitlines()
            toolchain[" ".join(command)] = lines[-1] if lines else ""
        prefix = Path(toolchain["lake env lean --print-prefix"])
        if not prefix.is_absolute() or not prefix.is_dir() or not (prefix / "bin" / "lean").is_file():
            raise Incomplete("Lean did not report an absolute installed toolchain prefix", reason="tool-missing")
        toolchain["distribution"] = self.installations.inventory(prefix)
        deps = self.root / ".lake" / "packages"
        dependencies = self.installations.inventory(deps)
        config = os.environ.get("LAKE_CONFIG")
        # Hash environment values to avoid recording credentials. Volatile orchestration values do not build inputs.
        environment = self.environment()
        verifier = {str(p.name): hash_file(p) for p in Path(__file__).parent.glob("*.py")}
        verifier["wrapper"] = hash_file(HERE / "scripts" / "tauceti-verify")
        for name in LOCAL_CHECKERS:
            verifier[name] = hash_file(HERE / "scripts" / name)
        sources = inventory(self.root, self.base)
        result = dict(
            sources=sources,
            root=str(self.root),
            dependencies=dependencies,
            base=self.base,
            scope=scope(self.root, self.base, self.policy),
            configuration=file_record(Path(config)) if config else None,
            environment=environment,
            toolchain=toolchain,
            verifier=verifier,
            policy_version=POLICY_VERSION,
            cache_generation=None,  # Retained so earlier receipts keep their fingerprints.
            python=dict(version=sys.version, executable=file_record(Path(sys.executable))),
            tools=self.tools_inputs(),
            lint_modules=file_record(Path(self.lint_modules)) if self.lint_modules else None,
        )
        if self.lazy_build:
            # Only a lazy request adds the key, so the fingerprints of ordinary verification are unchanged.
            # The plan this run needs (the whole library when the audit cannot be scoped) is bound with
            # the modules it builds, so a build that covered fewer is never reused for it.
            plan = self.lazy_plan()
            result["lazy_build"] = dict(
                service=lazy.SERVICE,
                max_revs=lazy.max_revs(),
                mode=plan.mode,
                targets=digest(plan.targets) if plan.mode == "lazy" else None,
            )
        return result

    def phase_commands(self, phase, modules):
        env = dict(os.environ)
        # Never let an inherited filter silently narrow the recorded scope.
        env.pop("AXIOMS_ONLY_MODULES", None)
        env.pop("LINT_ONLY_MODULES", None)
        selected = self.receipt["scope"]
        if phase == "build":
            if self.lazy and self.lazy["plan"].mode == "lazy":
                targets = self.lazy["plan"].targets
                return [(lazy.build_argv(targets), env)] if targets else []
            return [(["lake", "build", "--iofail"], env)]
        if phase == "axioms":
            if selected["mode"] == "unknown":
                raise Incomplete("axioms: changed modules unknown; refusing a whole-library local fallback")
            # This is local feedback, not CI certification. Never import the full library,
            # including for pin bumps/deletions/broad policies (CI owns their global checks).
            return [
                (
                    [
                        sys.executable,
                        str(HERE / "scripts/tauceti-local-axioms"),
                        "--modules",
                        str(modules),
                        "--root",
                        LEAN_ROOT,
                    ],
                    env,
                )
            ]
        if phase == "shim-expiry":
            script = self.root / "scripts/check-expired-mathlib-shims.py"
            if not script.exists():
                checker_in_base = git(
                    self.root, "ls-tree", "--name-only", self.base, "--", "scripts/check-expired-mathlib-shims.py"
                )
                if (self.root / LEAN_DIR / "mathlib-shims.json").exists() or checker_in_base:
                    raise Incomplete("shim-expiry: required checker is missing")
                return []  # Supported older TauCeti revisions have no shim registry/checker.
            merge = selected["merge_base"]
            if not merge:
                raise Incomplete("shim-expiry: cannot determine merge-base registry")
            self.check_tools()
            args = [sys.executable, str(script), "--fail-on-available"]
            baseline = self.directory / "base"
            baseline.mkdir(exist_ok=True)
            try:
                manifest = git(self.root, "show", f"{merge}:{LEAN_DIR}/mathlib-shims.json")
            except subprocess.CalledProcessError:
                manifest = None
            if manifest is not None:
                (baseline / "mathlib-shims.json").write_bytes(manifest)
                # No shell pipeline: both git and tar exits are checked independently.
                archive = self.directory / "base.tar"
                paths = base_shim_paths(self.root, merge, manifest)
                archive.write_bytes(git(self.root, "--literal-pathspecs", "archive", merge, "--", *paths))
                self.command("shim-baseline", ["tar", "-xf", str(archive), "-C", str(baseline)])
                args += ["--base-manifest", str(baseline / "mathlib-shims.json"), "--base-root", str(baseline)]
                pins = git(
                    self.root,
                    "diff",
                    "--no-ext-diff",
                    "--name-only",
                    merge,
                    "--",
                    "lake-manifest.json",
                    "lean-toolchain",
                )
                if not pins and self.policy != "bump":
                    args += ["--only-new"]
                    # As in CI's ordinary-PR scope: everything outside the complete diff is the
                    # merge base's, which passed the full scan, so the checker rescans only changed
                    # sources and sources dropped from the base registry instead of every module.
                    # Like CI, this assumes main passed the scan under the same checker rules.
                    changed = selected["changed"]
                    if checker_lines_preserve(changed) and shim_checker_scopes(script, self.root, env):
                        listing = self.directory / "shim-changed-paths.txt"
                        listing.write_text("".join(f"{path}\n" for path in changed))
                        args += ["--changed-paths", str(listing)]
            return [(args, env)]
        if phase not in {"module-system", "lint"}:
            raise ValueError(f"unknown verification phase {phase}")
        if phase == "lint" and selected["mode"] == "unknown":
            raise Incomplete(f"{phase}: changed modules unknown; CI owns the full checks")
        self.check_tools()
        shared = [sys.executable, str(HERE / "scripts/tauceti-local-checks")]
        common = ["--base", self.base, "--policy", self.policy, "--modules", str(modules)]
        if phase == "lint":
            lint_list = self.directory / "lint-modules.txt"
            selected_modules = set(selected["modules"])
            if self.lint_modules:
                from .verification_scope import MODULE

                for module in Path(self.lint_modules).read_text().splitlines():
                    module = module.strip()
                    if module and (
                        not MODULE.fullmatch(module.replace(".", "/") + ".lean")
                        or not (self.root / (module.replace(".", "/") + ".lean")).is_file()
                    ):
                        raise Incomplete(f"invalid explicit lint module: {module}")
                    if module:
                        selected_modules.add(module)
            lint_list.write_text("".join(m + "\n" for m in sorted(selected_modules)))
            common = ["--base", self.base, "--policy", self.policy, "--modules", str(lint_list)]
            return [(shared + [part] + common, env) for part in ("sources", "style", "environment")]
        if phase == "module-system" and (plan := self.lazy_plan()) and plan.mode == "lazy":
            common.append("--scoped")  # the audit of the changed modules: the others' outputs are not restored
        return [(shared + [phase] + common, env)]

    def lazy_plan(self):
        """The lazy build's plan, made once (None unless one was requested).

        It is made when the inputs are fingerprinted, before any phase can be reused. Only the build
        phase fetches, but the module-system phase must know the plan too: it audits
        just the changed modules after a lazy build, and a reused build still leaves the other
        modules' outputs unrestored. The lazy build needs Tools that can scope that audit; without
        them the plan is the whole-library build, whose outputs the audit finds.
        """
        if not self.lazy_build:
            return None
        if self.lazy is None:
            extra = Path(self.lint_modules).read_text().split() if self.lint_modules else []
            plan = lazy.plan(self.root, self.receipt["scope"], extra=extra)
            if plan.mode == "lazy" and "module-system" in self.requested and not module_system_scopes(dict(os.environ)):
                plan = lazy.Plan(
                    "full", "the installed TauCetiTools cannot scope the module-system audit", plan.changed
                )
            self.lazy = dict(plan=plan)
        return self.lazy["plan"]

    def lazy_fetching(self):
        """Whether Lake may download artifacts during this verification's build."""
        return bool(self.lazy and self.lazy["plan"].fetch)

    def lazy_targets(self):
        """The modules a lazy build of this verification builds, or None when it builds the whole library."""
        if self.lazy and self.lazy["plan"].mode == "lazy" and self.lazy["plan"].targets:
            return self.lazy["plan"].targets
        return None

    def prepare_lazy_build(self, record):
        """Plan the build phase and fetch the cache map it needs; Lake downloads artifacts as the build asks.

        A map that cannot be fetched is incomplete verification, never a failed one and never a silent
        compile of the library from scratch: rerun without the lazy build to do that on purpose.
        """
        plan = self.lazy_plan()
        record["lazy"] = plan.summary()
        counts = plan.summary()
        self.progress(
            f"build: {plan.mode} build ({plan.reason}): {counts['changed']} changed modules, "
            f"{counts['importers']} importers" + ("" if plan.fetch else "; no cache map to fetch")
        )
        self.save()
        if not plan.fetch:
            return
        revs = lazy.max_revs()
        argv = lazy.fetch_argv(revs)
        waits = lazy.challenge_backoff()
        failures = challenged = 0
        while True:
            try:
                text = self.command("build-map", argv, env=dict(os.environ))
                break
            except subprocess.CalledProcessError as error:
                why = lazy.classify_fetch(error.output or "")
                if why == "miss":
                    raise Incomplete(
                        f"no published TauCeti outputs within {revs} revisions of HEAD; merge main, raise "
                        "LAKE_CACHE_MAX_REVS, or verify without the lazy build to compile from scratch",
                        reason="cache-miss",
                    ) from error
                if why == "service":
                    raise Incomplete(
                        f"Lake has no cache service named {lazy.SERVICE!r}; define it in LAKE_CONFIG or "
                        '~/.lake/config.toml (docs/verification.md, "Lazy build")',
                        reason="cache-service",
                    ) from error
                if why == "challenge":
                    if challenged >= len(waits):
                        raise Incomplete(
                            'Cloudflare kept challenging the cache lookup (HTTP 403 "Just a moment...")',
                            reason="cache-fetch",
                        ) from error
                    pause = waits[challenged]
                    challenged += 1
                    self.progress(f"build-map: Cloudflare challenge; waiting {pause:g} s before retrying")
                else:
                    failures += 1
                    pause = lazy.TRANSFER_PAUSE_S
                    if failures >= 3:
                        raise Incomplete(
                            "the cache map could not be fetched after 3 attempts; see the build-map logs",
                            reason="cache-fetch",
                        ) from error
                if self.deadline is not None and time.monotonic() + pause >= self.deadline:
                    raise Incomplete(
                        "cache map fetch would pass the verification deadline", reason="deadline"
                    ) from error
                time.sleep(pause)
        record["lazy"]["cache_revision"] = lazy.cache_revision(text)
        self.save()

    def refresh_round_cache(self, record):
        """Prepare the round's TauCeti outputs again when the checkout has moved to a newer base
        (module-level `refresh_round_cache`), recording the outcome in the build phase's record."""
        found = refresh_round_cache(
            self.root,
            self.state,
            [(self.receipt.get("scope") or {}).get("merge_base")],
            None if self.deadline is None else self.deadline - time.monotonic(),
            self.directory / "cache",
            self.progress,
        )
        if found is not None:
            record["cache_refresh"] = found
            self.save()

    def note_lazy_build(self, record):
        """Record which modules the lazy build compiled and fetched, from the log of its last command."""
        entry = self.receipt["commands"][-1] if self.receipt["commands"] else None
        if not entry or entry.get("phase") != "build" or not Path(entry["log"]).is_file():
            return
        jobs = lazy.build_jobs(Path(entry["log"]).read_text(errors="replace"), self.lazy_targets())
        record["lazy"].update(jobs)
        if jobs.get("built_outside_count"):
            self.progress(
                f"build: Lake compiled {jobs['built_outside_count']} modules outside the build set "
                "(the published revision predates the merge base, or an artifact download failed)"
            )
        self.save()

    def check_tools(self):
        from . import verification_tools

        try:
            verification_tools.check(self.root, required=True)
        except verification_tools.Unavailable as error:
            raise Incomplete(str(error), reason=error.reason) from error

    def run(self):
        self.save()
        previous = {}
        self.live_lease = (self.directory / "live.lock").open("a+")
        fcntl.flock(self.live_lease, fcntl.LOCK_EX)
        cache = _HashCache(self.state, self.root)
        cache_token = _HASH_CACHE.set(cache)
        try:
            if any(phase in self.requested for phase in ("shim-expiry", "axioms", "module-system", "lint")):
                self.check_tools()

            def interrupted(signum, _):
                raise Incomplete(f"verification interrupted by signal {signum}", reason="signal")

            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                previous[sig] = signal.signal(sig, interrupted)
            raw = self.base_arg or os.environ.get("TAUCETI_VERIFY_BASE") or local_main(self.root)
            if not self.base_arg:
                from .verification_resources import rebased_base

                # A rebase past the worker's pin is scoped against the new merge base, not the
                # round's start: otherwise the diff holds everything main landed in between.
                if newer := rebased_base(self.root, raw):
                    self.progress(f"base: {newer[:12]}, the checkout's merge base after a rebase past {raw[:12]}")
                    raw = newer
            self.base = git(self.root, "rev-parse", "--verify", f"{raw}^{{commit}}").decode().strip()
            self.receipt["scope"] = scope(self.root, self.base, self.policy)
            self.progress(f"scope: {self.receipt['scope']['mode']}: {self.receipt['scope']['reason']}")
            candidate_sources = inventory(self.root, self.base)
            self.watch_names = source_names(self.root, self.base)
            self.watched = stamps([self.root / p for p in self.watch_names])
            inputs = self.inputs()
            cache.finish_import()
            self.watch()
            extra = list(Path(__file__).parent.glob("*.py")) + [
                HERE / "scripts" / name for name in ("tauceti-verify", *LOCAL_CHECKERS)
            ]
            extra += [p for root in self.installations.walked for p in files_under(root)]
            extra += [
                Path(entry["path"])
                for entry in inputs["toolchain"].values()
                if isinstance(entry, dict) and "path" in entry
            ]
            extra.append(Path(sys.executable))
            from . import verification_tools

            if config := verification_tools.configuration():
                extra.append(config)
            self.static_names = {root: {str(p) for p in files_under(root)} for root in self.installations.walked}
            if os.environ.get("LAKE_CONFIG"):
                extra.append(Path(os.environ["LAKE_CONFIG"]))
            if self.lint_modules:
                extra.append(Path(self.lint_modules))
            self.static_stamps.update(stamps(extra))
            fingerprint = digest(inputs)
            input_file = self.state / "verification-inputs" / f"{fingerprint}.json"
            if not input_file.exists():
                atomic(input_file, inputs)
            self.receipt.update(inputs=dict(path=str(input_file), sha256=fingerprint), fingerprint=fingerprint)
            if digest(inputs["sources"]) != digest(candidate_sources):
                raise Incomplete("candidate changed while preparing verification")
            modules = self.directory / "modules.txt"
            modules.write_text("".join(f"{m}\n" for m in self.receipt["scope"]["modules"]))
            self.save()
            early_sources = (
                len(self.requested) > 1
                and "lint" in self.requested
                and self.receipt["scope"]["mode"] != "unknown"
                and not (self.reuse and self.find_reuse(fingerprint, "lint"))
            )
            if early_sources:
                self.receipt["phases"]["lint"] = dict(status="incomplete", started_at=time.time(), ended_at=None)
                try:
                    self.command(
                        "lint",
                        [
                            sys.executable,
                            str(HERE / "scripts/tauceti-local-checks"),
                            "sources",
                            "--base",
                            self.base,
                            "--policy",
                            self.policy,
                        ],
                        env=dict(os.environ),
                    )
                except subprocess.CalledProcessError as error:
                    if error.returncode in {2, 75}:
                        raise Incomplete(
                            "local source checker unavailable; see the phase log",
                            reason="tool-missing" if error.returncode == 75 else "invalid-input",
                        ) from error
                    raise
            for phase in self.requested:
                self.watch()
                reused = self.find_reuse(fingerprint, phase) if self.reuse else None
                if reused:
                    self.receipt["phases"][phase] = dict(
                        status="success", reused_from=str(reused), started_at=time.time(), ended_at=time.time()
                    )
                    self.progress(f"{phase}: reused exact-input success ({reused})")
                    self.save()
                    continue
                record = self.receipt["phases"].get(phase) or dict(
                    status="incomplete", started_at=time.time(), ended_at=None
                )
                self.receipt["phases"][phase] = record
                self.save()
                if phase == "build" and self.lazy_build:
                    self.prepare_lazy_build(record)
                if phase == "build" and not self.lazy_fetching():
                    self.refresh_round_cache(record)
                if phase == "module-system" and (plan := self.lazy_plan()) and plan.mode == "lazy":
                    record["scoped"] = True
                downloading = phase == "build" and self.lazy_fetching()  # only the build lets Lake download
                for argv, env in self.phase_commands(phase, modules):
                    if early_sources and phase == "lint" and "sources" in argv:
                        continue
                    try:
                        self.command(phase, argv, env=env, idle=lazy.idle_limit() if downloading else None)
                    except subprocess.CalledProcessError as error:
                        if phase == "shim-expiry":
                            self.check_tools()  # A removed runtime dependency is not a source defect.
                        local_lint = any(str(arg).endswith("/scripts/tauceti-local-checks") for arg in error.cmd)
                        if (phase == "axioms" or local_lint) and error.returncode in {2, 75}:
                            raise Incomplete(
                                f"local {phase} checker unavailable; see the phase log",
                                reason="tool-missing" if error.returncode == 75 else "invalid-input",
                            ) from error
                        raise
                    finally:
                        if downloading:
                            self.note_lazy_build(record)
                self.validate_inputs(inputs)
                record.update(status="success", ended_at=time.time(), validated_fingerprint=fingerprint)
                self.index_success()
            # Recompute bytes, pins, dependencies, toolchain, environment and verifier after all tools exit.
            self.validate_inputs(inputs, full=True)
            self.receipt.update(status="success", ended_at=time.time())
            self.index_success()
        except subprocess.CalledProcessError as error:
            probing = bool(self.receipt["commands"] and self.receipt["commands"][-1]["phase"] == "toolchain")
            self.receipt.update(
                status="incomplete" if probing else "failed",
                incomplete_reason="toolchain" if probing else None,
                error=f"command exited {error.returncode}: {error.cmd}",
            )
        except Incomplete as error:
            self.receipt.update(status="incomplete", error=str(error), incomplete_reason=error.reason)
        except (Die, OSError, ValueError, RuntimeError) as error:
            self.receipt.update(status="incomplete", error=str(error), incomplete_reason="preparation")
        finally:
            self.receipt["ended_at"] = time.time()
            # Retain the legacy field for readers; local checks no longer import an environment.
            self.receipt["audit_phase_timings"] = []
            for phase in self.receipt["phases"].values():
                if phase.get("ended_at") is None:
                    phase.update(ended_at=self.receipt["ended_at"], status=self.receipt["status"])
            if self.receipt["status"] == "incomplete":
                self.receipt.update(
                    result_type="incomplete",
                    next_action=self.receipt.get("next_action") or "repair verification inputs and invoke verify again",
                )
            self.save()
            for sig, handler in previous.items():
                signal.signal(sig, handler)
            self.live_lease.close()
            _HASH_CACHE.reset(cache_token)
            # Bound the metadata cache; immutable input blobs and receipts retain durable evidence.
            try:
                cache.save(self.installations.validated)
            except OSError as error:
                self.progress(f"verification hash cache unavailable: {error}")
            shutil.rmtree(self.directory / "base", ignore_errors=True)
            (self.directory / "base.tar").unlink(missing_ok=True)
            if self.receipt["status"] == "incomplete":
                report_runtime("verification-incomplete", verification_phase=None, detail=self.receipt.get("error"))
            else:
                report_runtime("working", verification_phase=None)
        return self.receipt

    def index_success(self):
        index = self.state / "verification-index" / f"{self.receipt['fingerprint']}.json"
        index.parent.mkdir(parents=True, exist_ok=True)
        with index.with_suffix(".lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            entries = read_json(index)
            for phase, result in self.receipt["phases"].items():
                if "reused_from" not in result and result.get("validated_fingerprint") == self.receipt["fingerprint"]:
                    entries[phase] = str(self.path)
            # Publish the receipt before its index; interrupted publication never grants evidence.
            self.save()
            atomic(index, entries)

    def find_reuse(self, fingerprint, phase):
        # These cheap checks inspect build outputs. A source-only fingerprint cannot certify
        # that a stage-only check saw artifacts produced by a subsequent build.
        if phase in {"axioms", "module-system"}:
            return None
        entry = read_json(self.state / "verification-index" / f"{fingerprint}.json").get(phase)
        if not isinstance(entry, str):
            return None
        path = Path(entry)
        old = read_json(path)
        phases = old.get("phases")
        inputs = old.get("inputs")
        if not isinstance(phases, dict) or not isinstance(inputs, dict) or not isinstance(inputs.get("path"), str):
            return None
        evidence = phases.get(phase)
        if not isinstance(evidence, dict):
            return None
        if (
            old.get("schema") == SCHEMA
            and (old.get("status") == "success" or evidence.get("validated_fingerprint") == fingerprint)
            and old.get("fingerprint") == fingerprint
            and evidence.get("status") == "success"
            and Path(old.get("inputs", {}).get("path", "")).is_file()
        ):
            return path
        return None


def refresh_round_cache(root: Path, state: Path, bases, seconds_left, logdir: Path, progress) -> dict | None:
    """Prepare the round's TauCeti outputs again when the checkout has moved to a newer base.

    The worker installs the published outputs for the round's HEAD and main as they were when it
    started (`agents.PR_CACHE_PREPARED`). An agent that then rebases onto a main that has moved
    on builds against outputs from the old base, and Lake recompiles every module main changed
    in between: thousands, for a large landing, past the verification deadline. So when a merge
    base (one of ``bases``, or HEAD's with the live base branch) is neither prepared commit nor an
    ancestor of one, this runs the worker's own preparation again (`agents.prepare_host_build_caches`:
    the host's maps and archives, Lake's fetch only for what is missing). Both `tauceti-verify` and
    `tauceti-local-checks verify` call this, and they share the marker under ``state``, so a round
    prepares each newer base once. This is only a speed-up: if it cannot run, the build runs as
    before. Returns the outcome (`merge_base` with `seconds` or `error`), or None when nothing ran.
    """
    from . import agents

    prepared = os.environ.get(agents.PR_CACHE_PREPARED, "").split()
    if os.environ.get(agents.PR_CACHE_INSTALLED) != "1" or not prepared:
        return None
    # The worker pins TAUCETI_VERIFY_BASE to main as the round started, so the scope's merge base
    # stays there after a rebase: the base branch's live ref names where the checkout now is.
    live = merge_base(root, "HEAD", "origin/" + os.environ.get("TAUCETI_BASE_BRANCH", "main"))
    bases = list(dict.fromkeys(b for b in (*bases, live) if b))
    marker = state / "round-cache-refresh.json"
    cache = os.environ.get("LAKE_CACHE_DIR", "")
    known = read_json(marker)
    covered = list(prepared)
    if known.get("cache") == cache and known.get("prepared") == prepared:
        covered += [c for c in known.get("covered", []) if isinstance(c, str)]
    newer = [b for b in bases if not any(is_ancestor(root, b, commit) for commit in covered)]
    if not newer:
        return None
    if seconds_left is not None and seconds_left < REFRESH_MIN_S:
        return None
    merge = newer[0]
    progress(
        f"build: merge base {merge[:12]} is newer than the round's prepared outputs "
        f"({', '.join(c[:12] for c in prepared)}); preparing the host's outputs for it"
    )
    from .build_cache_wait import ENABLE
    from .runtime_status import STATUS_ENV

    env = dict(os.environ)
    env.pop(ENABLE, None)  # the round has started: no deferral, just the outputs
    env.pop(agents.PR_CACHE_INSTALLED, None)  # set again only if this preparation installs them
    env.pop(agents.PR_CACHE_PREPARED, None)
    # The worker's lease descriptors: this process does not hold them (an intermediate shell may
    # have closed them, or reused their numbers), and the view they lease is already this one's.
    env.pop("TAUCETI_SHARED_MATHLIB_LEASE_FD", None)
    started = time.time()
    status = os.environ.pop(STATUS_ENV, None)  # a failure here is not the worker's to report
    error = None
    try:
        # Already inside the agent's shared Mathlib view: run Lake directly, not in a second one.
        agents.prepare_host_build_caches(root, env, logdir, runner=[])
    except Incomplete:
        raise  # a signal, not a failed speed-up
    except Exception as caught:  # noqa: BLE001 - a missed speed-up never fails verification
        error = f"{type(caught).__name__}: {caught}"
    finally:
        if status is not None:
            os.environ[STATUS_ENV] = status
    if error is None and env.get(agents.PR_CACHE_INSTALLED) != "1":
        error = "the preparation installed nothing (a workspace Lake cannot load, or caching is disabled)"
    if error is not None:
        progress(f"build: preparing outputs for {merge[:12]} failed ({error}); building without them")
        return dict(merge_base=merge, error=error)
    found = dict(merge_base=merge, seconds=round(time.time() - started, 1))
    now = env.get(agents.PR_CACHE_PREPARED, "").split()
    with contextlib.suppress(OSError):
        atomic(marker, dict(cache=cache, prepared=prepared, covered=[*covered[len(prepared) :], *newer, *now]))
    return found


def merge_base(root: Path, *commits: str) -> str | None:
    """The commits' merge base, or None when Git cannot name one (an unknown ref, unrelated history)."""
    found = subprocess.run(
        ["git", "merge-base", *commits], cwd=root, capture_output=True, text=True, stdin=subprocess.DEVNULL
    )
    return found.stdout.strip() or None if found.returncode == 0 else None


def is_ancestor(root: Path, commit: str, descendant: str) -> bool:
    """Whether ``commit`` is ``descendant`` or one of its ancestors (False when either is unknown)."""
    return (
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", commit, descendant],
            cwd=root,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        == 0
    )


def base_shim_paths(root: Path, merge: str, manifest: bytes) -> list[str]:
    """The merge-base paths the shim checker reads under ``--base-root`` (literal pathspecs).

    The checker opens only the base registry and the base registry's own sources there, so
    extracting those instead of every library module gives it identical inputs. A registry it
    cannot read falls back to the whole library: the checker then reports the registry error.
    """
    try:
        entries = json.loads(manifest)
    except ValueError:
        return [LEAN_DIR]
    wanted = {f"{LEAN_DIR}/mathlib-shims.json"}
    for entry in entries if isinstance(entries, list) else [None]:
        sources = entry.get("sources") if isinstance(entry, dict) else None
        if not isinstance(sources, list) or not all(isinstance(source, str) for source in sources):
            return [LEAN_DIR]
        # The checker reads each source as ``base_root / Path(source)``; match its normal form.
        wanted.update(PurePosixPath(source).as_posix() for source in sources)
    # A base registry may name a source its own commit lacks; the checker reports it if it matters.
    names = git(root, "ls-tree", "-r", "-z", "--name-only", merge, "--", LEAN_DIR).split(b"\0")
    present = {name.decode(errors="surrogateescape") for name in names if name}
    return sorted(wanted & present)


def shim_checker_scopes(script: Path, root: Path, env: dict) -> bool:
    """Whether this checkout's shim checker accepts ``--changed-paths`` (TauCetiTools #203).

    Ask the checker itself, through the same interpreter and environment as the real run: older
    standalone checkers reject the option, and any doubt keeps the full scan.
    """
    try:
        completed = subprocess.run(
            [sys.executable, str(script), "--help"],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0 and "--changed-paths" in completed.stdout


def module_system_scopes(env: dict | None = None) -> bool:
    """Whether the installed Tools can audit only a module list (`module-system --scoped`).

    Asked of the dispatcher itself, as for the shim checker: an older Tools ignores `--modules` and
    audits, and needs the outputs of, every module, so any doubt keeps the whole-library build.
    """
    try:
        completed = subprocess.run(
            [sys.executable, str(HERE / "scripts/tauceti-local-checks"), "module-system", "--help"],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0 and "--scoped" in completed.stdout


def checker_lines_preserve(paths) -> bool:
    """Whether the checker's ``splitlines()`` reader would read back exactly these paths."""
    return all(path and path.splitlines() == [path] for path in paths)


def add_parser(sub):
    parser = sub.add_parser("verify", help="synchronously verify exact local inputs; never query GitHub")
    parser.add_argument("--stage", choices=(*STAGES, "all"), default="all")
    parser.add_argument(
        "--lint-modules", type=Path, help="additional existing TauCeti modules to lint; list outside the checkout"
    )
    parser.add_argument("--base", help="resolved canonical-main commit; defaults to the round's pinned SHA")
    parser.add_argument(
        "--json", action="store_true", help="emit exactly one JSON result on stdout; progress on stderr"
    )
    parser.add_argument("--no-reuse", action="store_true", help="run requested phases even when exact evidence exists")
    parser.add_argument(
        "--lazy-build",
        action="store_true",
        help="fetch only the cache map and build the changed modules and their importers "
        "(TAUCETI_VERIFY_LAZY_BUILD=1 does the same)",
    )


def command(args):
    state = Path(
        os.environ.get("TAUCETI_VERIFY_STATE")
        or legacy_data_root(HERE) / "state" / os.environ.get("TAUCETI_WORKER_ID", "local")
    )
    try:
        root = Path(git(Path.cwd(), "rev-parse", "--show-toplevel").decode().strip()).resolve()
        verification = Verification(
            root,
            state,
            base=args.base,
            stage=args.stage,
            reuse=not args.no_reuse,
            policy=os.environ.get("TAUCETI_VERIFY_POLICY", "ordinary"),
            lint_modules=getattr(args, "lint_modules", None),
            lazy_build=lazy.requested(getattr(args, "lazy_build", False)),
        )
        from .round_phases import timed

        with timed("verify"):
            result = verification.run()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        result = dict(schema=SCHEMA, status="incomplete", error=str(error))
    if args.json:
        print(json.dumps(result, sort_keys=True, ensure_ascii=True))
    else:
        print(f"verification: {result['status']} ({result.get('receipt', 'no receipt')})")
        if result.get("error"):
            print(result["error"], file=sys.stderr)
    return 0 if result["status"] == "success" else 1
