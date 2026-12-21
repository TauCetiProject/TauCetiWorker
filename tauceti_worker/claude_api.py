"""Host accounting bridge for Claude subprocesses, including external engines."""

from __future__ import annotations

import atexit
import contextlib
import json
import os
import shlex
import shutil
import stat
import sys
import threading
import time
import uuid
from pathlib import Path

from .budget import ACCOUNTING_ERRORS, Budget, BudgetError, admission_pause, budget_dir, process_identity
from .claude_api_client import api_environment, atomic, authenticate, warning
from .runtime_status import report_runtime

CURRENT_CONTEXT = None


def blocked_reason():
    return CURRENT_CONTEXT.blocked_reason if CURRENT_CONTEXT is not None else None


def blocked_failure():
    if CURRENT_CONTEXT is not None and CURRENT_CONTEXT.blocked_reason:
        return admission_failure(CURRENT_CONTEXT.blocked_reason, state=CURRENT_CONTEXT.wait_state)
    return None


def credit_refused():
    """Whether the provider refused a call in the current context for lack of credit."""
    return bool(CURRENT_CONTEXT is not None and CURRENT_CONTEXT.credit_refused)


def provider_served():
    """When the earliest call in the current context that exited successfully was admitted, or None.

    Only a native exit 0 counts as the provider serving: a transport failure, another HTTP error or
    a killed process proves nothing about the account's credit."""
    if CURRENT_CONTEXT is None or CURRENT_CONTEXT.credit_refused or not CURRENT_CONTEXT.served:
        return None
    return min(CURRENT_CONTEXT.served)


CREDIT_REFUSAL = "provider credit balance exhausted"


def check_result(rc):
    """Some engines swallow child exits; an entirely refused unit still waited."""
    from .config import AdmissionUnavailable

    if failure := blocked_failure():
        if rc != 0 or (isinstance(failure, AdmissionUnavailable) and not CURRENT_CONTEXT.launched):
            raise failure


def admission_failure(message, *, state=None):
    from .config import AdmissionUnavailable, NoProgress

    waiting = message.startswith(("waiting", "unresolved", "API throughput", "provider session", "ledger repair"))
    return AdmissionUnavailable(message, state=state or "waiting-budget") if state or waiting else NoProgress(message)


def review_environment():
    if not api_mode() or CURRENT_CONTEXT is None:
        return None
    return {**os.environ, "ANTHROPIC_API_KEY": (CURRENT_CONTEXT.directory / "key").read_text()}


def safe_message(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd) as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
            raise BudgetError("invalid accounting message file")
        return json.load(file)


def configure_api(args, agent):
    mode = getattr(args, "claude_billing", "subscription")
    enabled = getattr(args, "budget", False)
    keyfile = getattr(args, "anthropic_api_key_file", None)
    if mode != "api":
        if enabled or keyfile:
            raise BudgetError("--budget and --anthropic-api-key-file require --claude-billing api")
        os.environ.pop("TAUCETI_CLAUDE_BILLING", None)
        return
    if agent != "claude":
        raise BudgetError("--claude-billing api requires --agent claude")
    if getattr(args, "ignore_quota", False) and getattr(args, "cmd", None) != "_round":
        raise BudgetError("API mode does not use --ignore-quota")
    # Flags override only their matching variables. Validate after that resolution,
    # including inherited worker-manager env, before creating any API credentials.
    paced = any(
        str(value or "").strip()
        for dest, variable in (
            ("pace", "TAUCETI_PACE"),
            ("pace_claude", "TAUCETI_PACE_CLAUDE"),
            ("pace_codex", "TAUCETI_PACE_CODEX"),
            ("pace_agy", "TAUCETI_PACE_AGY"),
        )
        for value in [getattr(args, dest, None) if getattr(args, dest, None) is not None else os.environ.get(variable)]
    )
    if getattr(args, "quota_cmd", None) or paced or getattr(args, "auto_refresh", False):
        raise BudgetError("API mode does not use subscription pacing or OAuth refresh")
    directory = budget_dir().resolve()
    os.environ["TAUCETI_BUDGET_DIR"] = str(directory)
    os.environ["TAUCETI_CLAUDE_BILLING"] = "api"
    os.environ["TAUCETI_USE_BUDGET"] = "1" if enabled else "0"
    if keyfile:
        path = Path(keyfile).expanduser().resolve()
        key = path.read_text().strip()
        os.environ["TAUCETI_ANTHROPIC_KEY_FILE"] = str(path)
        args.anthropic_api_key_file = str(path)
    else:
        key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
        os.environ.pop("TAUCETI_ANTHROPIC_KEY_FILE", None)
    if not key or "\n" in key or "\r" in key:
        raise BudgetError("API mode needs ANTHROPIC_API_KEY or --anthropic-api-key-file containing one key")
    if not keyfile:
        credentials = directory / "credentials"
        credentials.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = credentials / uuid.uuid4().hex
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as file:
            file.write(key)
        atexit.register(path.unlink, missing_ok=True)
    args.anthropic_api_key_file = str(path)
    os.environ["TAUCETI_ANTHROPIC_KEY_FILE"] = str(path)
    os.environ.pop("ANTHROPIC_API_KEY", None)
    from .usage_supervisor import ensure_supervisor

    ensure_supervisor(directory)


def api_mode():
    return os.environ.get("TAUCETI_CLAUDE_BILLING") == "api"


class ClaudeAPIContext:
    def __init__(self, worker, phase, *, host=True, model=None):
        self.worker = worker
        self.phase = phase
        self.host = host
        self.model = model
        self.budget = Budget()
        self.enabled = os.environ.get("TAUCETI_USE_BUDGET") == "1"
        self.directory = self.budget.directory / "bridges" / uuid.uuid4().hex
        self.bin = self.directory / "bin"
        self.inbox = self.directory / "inbox"
        self.outbox = self.directory / "outbox"
        self.stop = threading.Event()
        self.errors = []
        self.invocations = set()
        self.launch_failures = set()
        self.admission_ids = {}
        self.models = {}
        self.deferred_admissions = {}
        self.blocked_reason = None
        self.wait_state = None
        # When fleet capacity first refused this context's prepared launch. Published as
        # launch_held_since, so a reduced fleet allowance goes to held work before idle workers.
        self.held_since = None
        # Set when the provider refused a call for lack of credit. A review stops there: its later
        # calls would be refused identically (provider_pause pauses the host's reviews).
        self.credit_refused = False
        self.admitted_at = {}  # invocation -> when it was admitted
        self.served = []  # admission times of invocations whose native process exited 0
        self.previous_path = os.environ.get("PATH", "")
        self.previous_context = os.environ.get("TAUCETI_API_CONTEXT")
        self.previous_cmd = os.environ.get("TAUCETI_CLAUDE_CMD")
        self.parent_context = CURRENT_CONTEXT

    @property
    def launched(self):
        # Admissions are conservatively counted until a zero-spend launch failure is confirmed.
        return bool(self.invocations - self.launch_failures)

    def __enter__(self):
        try:
            return self.start()
        except BaseException:
            self.stop.set()
            for name in ("thread", "heartbeat_thread"):
                thread = getattr(self, name, None)
                if thread is not None and thread.is_alive():
                    thread.join()
            self.restore()
            self.cleanup_key()
            raise

    def start(self):
        global CURRENT_CONTEXT
        from .fleet_capacity import admission_reason as fleet_admission_reason

        if reason := fleet_admission_reason(self.worker):
            raise admission_failure(reason, state="waiting-capacity")
        if self.enabled:
            snapshot = self.budget.runtime_snapshot(worker=self.worker, model=self.model, phase=self.phase)
            reason = admission_pause(snapshot, worker=self.worker, model=self.model) if snapshot else None
            if reason:
                if self.model:
                    with contextlib.suppress(*ACCOUNTING_ERRORS):
                        self.budget.wait_for_admission(self.worker, self.model, self.phase, reason)
                report_runtime("waiting-budget", detail=reason, budget=snapshot)
                raise admission_failure(reason, state="waiting-budget")
        from .usage_supervisor import ensure_supervisor

        ensure_supervisor(self.budget.directory)
        self.directory.mkdir(parents=True, mode=0o700)
        self.bin.mkdir(mode=0o700)
        self.inbox.mkdir(mode=0o700)
        self.outbox.mkdir(mode=0o700)
        key = os.environ.get("ANTHROPIC_API_KEY", "")
        if path := os.environ.get("TAUCETI_ANTHROPIC_KEY_FILE"):
            key = Path(path).read_text().strip()
        keyfile = self.directory / "key"
        fd = os.open(keyfile, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as file:
            file.write(key)
        real = shlex.split(os.environ.get("TAUCETI_CLAUDE_CMD", "claude"))
        binary = shutil.which(real[0])
        if binary:
            real[0] = str(Path(binary).resolve())
        if self.host:
            if not binary:
                raise BudgetError("Claude executable not found")
            try:
                authenticate(real, api_environment(keyfile))
            except (RuntimeError, OSError) as error:
                raise BudgetError(str(error)) from None
        shim = self.bin / "claude"
        shutil.copy(Path(__file__).with_name("claude_api_client.py"), shim)
        for name in ("usage_accounting.py", "usage_lifecycle.py", "prices.json"):
            shutil.copy(Path(__file__).with_name(name), self.bin / name)
        usage = self.budget.directory / "usage" / self.directory.name
        usage.mkdir(mode=0o700, exist_ok=True, parents=True)
        # Use the actual host interpreter even on systems whose python3 is older than 3.11.
        text = shim.read_text().replace("#!/usr/bin/env python3", f"#!{sys.executable}", 1)
        shim.write_text(text)
        shim.chmod(0o700)
        self.config = dict(
            command=real,
            key=str(keyfile),
            bridge=str(self.directory),
            wait=False,
            usage_dir=str(usage),
            phase=self.phase,
        )
        if deadline := os.environ.get("TAUCETI_ROUND_DEADLINE"):
            # Sandboxed shims copy this config without the host environment; they bound capacity holds by it.
            self.config["deadline"] = float(deadline)
        atomic(self.bin / "config.json", self.config)
        os.environ["PATH"] = f"{self.bin}:{self.previous_path}"
        os.environ["TAUCETI_API_CONTEXT"] = str(self.directory)
        os.environ["TAUCETI_CLAUDE_CMD"] = str(shim)
        (self.outbox / "heartbeat").touch()
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()
        self.heartbeat_thread = threading.Thread(target=self.heartbeat, daemon=True)
        self.heartbeat_thread.start()
        CURRENT_CONTEXT = self
        return self

    def handle(self, request):
        action = request["action"]
        if action == "preflight-failed":
            self.wait_state = None
            self.blocked_reason = "Claude API authentication unavailable"
            return dict(ok=True)
        if action == "provider-refusal":
            if request.get("id") not in self.invocations or request.get("kind") != "credit":
                raise BudgetError("provider refusal requires an admitted invocation and a known kind")
            self.credit_refused = True
            return dict(ok=True, stop=self.phase == "review")
        if action == "admit":
            from .fleet_capacity import admission_reason as fleet_admission_reason

            if self.credit_refused and self.phase == "review":
                # The provider already refused this review for lack of credit; its next call would
                # be refused too. The shim reports this as a local admission refusal, which the
                # review engine counts toward its provider-down abort.
                return dict(allowed=False, reason=CREDIT_REFUSAL)

            # A context can launch multiple calls or resume a paid session.
            # Once admitted, finish this work unit even if CI takes capacity.
            # A review was admitted when its round and this context started (start). Its engine
            # builds nothing before or between its calls (sources and diffs only; the reviewer has
            # no shell) and peaks well under 1 GB, so a later memory hold on its first call only
            # delays, or after two refused holds aborts, a review that is already prepared. The
            # recheck here is for rounds that build Lean between context start and their first call.
            if not self.launched and self.phase != "review" and (reason := fleet_admission_reason(self.worker)):
                self.blocked_reason = reason
                self.wait_state = "waiting-capacity"
                if self.held_since is None:
                    self.held_since = time.time()
                report_runtime(self.wait_state, detail=reason, launch_held_since=self.held_since)
                # The shim holds prepared work for fleet capacity; other refusals end the round.
                return dict(allowed=False, reason=reason, capacity=True)
            ticket = request["id"]
            if not isinstance(ticket, str) or len(ticket) != 32 or not isinstance(request["model"], str):
                raise BudgetError("invalid admission request")
            from .usage_lifecycle import identity
            from .usage_supervisor import ensure_supervisor, register, registration

            ensure_supervisor(self.budget.directory)

            boundary = request.get("boundary")
            if boundary is not None and boundary != safe_message(self.outbox / "active-boundary.json").get("boundary"):
                raise BudgetError("API admission belongs to a different container boundary")
            invocation = self.admission_ids.setdefault(ticket, uuid.uuid4().hex)
            lifecycle = registration(
                invocation,
                ticket,
                self.directory,
                request.get("process"),
                enabled=self.enabled,
                allow_remote=not self.host,
                boundary=boundary,
                supervisor_view=safe_message(self.budget.directory / "usage-supervisor.json")["owner"].get("view"),
                owner=process_identity(),
                parent=identity(os.getppid()),
                deadline=float(os.environ["TAUCETI_ROUND_DEADLINE"])
                if os.environ.get("TAUCETI_ROUND_DEADLINE")
                else None,
            )
            if self.enabled:
                from .activity_attribution import invocation_context

                answer = self.budget.admit_work(
                    invocation,
                    self.worker,
                    request["model"],
                    self.phase,
                    bridge=str(self.directory),
                    resume=request.get("resume"),
                    owner=process_identity(),
                    lifecycle=lifecycle,
                    activity=invocation_context(self.phase),
                )
            else:
                answer = dict(allowed=True)
            if answer["allowed"]:
                if answer.get("recorded") is False:
                    # Keep process supervision working even without a ledger row.
                    lifecycle["unrecorded_admit"] = answer["unrecorded_admit"]
                    self.deferred_admissions[invocation] = answer["unrecorded_admit"]
                    self.errors.append("ledger write unavailable; work continued: " + answer["accounting_error"])
                register(self.budget.directory, lifecycle)
                self.invocations.add(invocation)
                self.admitted_at.setdefault(invocation, time.time())
                self.models[invocation] = request["model"]
                self.blocked_reason = None
                self.wait_state = None
                self.held_since = None
                answer["id"] = invocation
                report_runtime(
                    "running",
                    phase=self.phase,
                    launch_held_since=None,
                    claude_billing="api",
                    detail="Claude API session running",
                    **({"budget": self.budget.runtime_snapshot() or {}} if self.enabled else {}),
                )
            else:
                self.blocked_reason = answer["reason"]
                self.wait_state = "waiting-budget"
                report_runtime("waiting-budget", detail=answer["reason"], budget=self.budget.runtime_snapshot() or {})
            return answer
        if action == "settle":
            self.record(request)
            return dict(ok=True)
        if action == "cooldown":
            if self.models.get(request["id"]) != request["model"]:
                raise BudgetError("cooldown requires an admitted invocation and its model")
            self.budget.cooldown(request["model"], min(3600, float(request["seconds"])))
            return dict(ok=True)
        raise BudgetError("unknown bridge request")

    def record(self, receipt):
        if receipt["id"] not in self.invocations:
            raise BudgetError("receipt has no admission in this bridge")
        if receipt.get("outcome") == "exit:0" and receipt["id"] in self.admitted_at:
            self.served.append(self.admitted_at[receipt["id"]])
        if receipt["outcome"] == "launch-failed":
            self.launch_failures.add(receipt["id"])
            self.wait_state = None
            self.blocked_reason = "native Claude launch failed before spending"
        if not self.enabled:
            return
        if receipt["id"] in self.deferred_admissions:
            self.budget.restore_admission(self.deferred_admissions[receipt["id"]])
            self.deferred_admissions.pop(receipt["id"])
        self.budget.settle_receipt(receipt)

    def heartbeat(self):
        while not self.stop.is_set():
            if not self.thread.is_alive():
                return
            (self.outbox / "heartbeat").touch()
            self.stop.wait(1)

    def serve(self):
        while not self.stop.is_set():
            for path in self.inbox.glob("*.request"):
                if len(path.stem) != 32 or any(c not in "0123456789abcdef" for c in path.stem):
                    continue
                reply = self.outbox / (path.stem + ".reply")
                if reply.exists():
                    continue
                message = {}
                try:
                    message = safe_message(path)
                    response = self.handle(message)
                except Exception as error:
                    response = dict(error=str(error))
                    message = {}
                    self.errors.append(str(error))
                try:
                    if message.get("reply", True):
                        atomic(reply, response)
                    else:
                        path.unlink(missing_ok=True)
                except OSError as error:
                    self.errors.append(str(error))
            for reply in self.outbox.glob("*.reply"):
                if not (self.inbox / (reply.stem + ".request")).exists():
                    try:
                        reply.unlink(missing_ok=True)
                    except OSError as error:
                        self.errors.append(str(error))
            self.stop.wait(0.1)

    def __exit__(self, *_):
        try:
            self.finish()
        finally:
            # After finish has joined the bridge thread, so no request in flight can mark a hold again.
            if self.held_since is not None:
                self.held_since = None
                report_runtime(launch_held_since=None)
            self.restore()
            self.cleanup_key()

    def cleanup_key(self):
        try:
            (self.directory / "key").unlink(missing_ok=True)
        except OSError as error:
            warning(f"tauceti API accounting: private key cleanup pending ({type(error).__name__})")

    def finish(self):
        self.stop.set()
        self.thread.join()
        self.heartbeat_thread.join()
        # Drain durable receipts even if a child died before receiving its settlement acknowledgement.
        for path in self.inbox.glob("*.receipt"):
            try:
                self.record(safe_message(path))
            except Exception as error:
                self.errors.append(str(error))
        if self.enabled:
            try:
                with self.budget.locked():
                    state = self.budget.current()
                    sessions = {
                        invocation: state["sessions"][invocation]
                        for invocation in self.invocations
                        if invocation in state["sessions"]
                    }
                for invocation in self.invocations:
                    if invocation not in sessions:
                        continue
                    if sessions[invocation]["status"] != "settled":
                        recovered = self.budget.recover_usage(invocation, allow_live_owner=True)
                        if not recovered and sessions[invocation]["status"] == "active":
                            self.budget.settle(invocation, None, "missing cost receipt")
                report_runtime(budget=self.budget.snapshot())
            except (BudgetError, OSError) as error:
                self.errors.append(str(error))
        if self.errors:
            warning("tauceti API accounting: " + "; ".join(self.errors))

    def restore(self):
        global CURRENT_CONTEXT
        os.environ["PATH"] = self.previous_path
        CURRENT_CONTEXT = self.parent_context
        for variable, old in (
            ("TAUCETI_API_CONTEXT", self.previous_context),
            ("TAUCETI_CLAUDE_CMD", self.previous_cmd),
        ):
            if old is None:
                os.environ.pop(variable, None)
            else:
                os.environ[variable] = old


def api_context(worker, phase, *, host=True, model=None):
    return ClaudeAPIContext(worker, phase, host=host, model=model) if api_mode() else contextlib.nullcontext()
