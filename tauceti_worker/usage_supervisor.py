"""Local usage recovery outside round process groups and agent sandboxes.

Only new, explicitly registered invocations participate. Journals, receipts and
ledger corrections remain the authority; lifecycle observations never close a
journal or turn a stopped process into proof of exact expenditure.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from .budget import ACCOUNTING_ERRORS, Budget, BudgetError, LedgerError, bridge_owner_alive, money
from .claude_api import safe_message
from .usage_accounting import session_usage, usage_path
from .usage_lifecycle import alive, durable, identity, resolve

# How often a supervisor pass interrupts recovery work to serve newly waiting exec gates.
LAUNCH_PASS_SECONDS = 1.0


def lifecycle_path(directory, invocation):
    return Path(directory) / "lifecycles" / (invocation + ".json")


def read_lifecycle(directory, invocation):
    try:
        path = lifecycle_path(directory, invocation)
        try:
            value = safe_message(path)
        except FileNotFoundError:
            value = safe_message(path.parent / "done" / path.name)
        if value.get("version") != 1 or value.get("id") != invocation:
            raise ValueError("invalid usage lifecycle")
        return value
    except FileNotFoundError:
        return None


def invocation_lifecycle(directory, session):
    value = read_lifecycle(directory, session["id"]) or session.get("lifecycle")
    if value and value["phase"] == "admitted":
        try:
            permit = safe_message(Path(value["bridge"]) / "outbox" / (value["id"] + ".permit"))
            if permit.get("id") != value["id"]:
                raise ValueError("native permit invocation mismatch")
            value = {
                **value,
                "phase": "permitted",
                "native": permit.get("native", {"unsupported": True}),
                "gate": permit["gate"],
            }
        except FileNotFoundError:
            pass
    return value


def invocation_alive(directory, session, *, legacy_owner=True):
    value = invocation_lifecycle(directory, session)
    if value is None:
        return legacy_owner and bridge_owner_alive(session.get("owner"))
    if value.get("phase") == "reconciled":
        return False
    if value.get("external"):
        return not external_exit_proved(value)
    return alive(value["shim"]) or bool(value.get("native") and alive(value["native"]))


def external_exit_proved(value):
    """VM PIDs are never interpreted on the host. Require an exact native receipt.

    A remote bridge death alone leaves liveness unknown and retains the reserve.
    The copied shim records its native wait result with the exec gate's birth ID.
    """
    bridge, invocation = Path(value["bridge"]), value["id"]
    try:
        boundary = safe_message(bridge / "outbox" / ("boundary-" + str(value.get("boundary")) + ".stopped.json"))
        if (
            value.get("boundary")
            and boundary.get("bridge") == bridge.name
            and boundary.get("boundary") == value["boundary"]
        ):
            return True
    except FileNotFoundError:
        pass
    for suffix in ("terminal", "no-exec"):
        try:
            proof = safe_message(bridge / "inbox" / (invocation + "." + suffix))
            if proof.get("id") == invocation and value.get("gate") and proof.get("native") == value["gate"]:
                return True
        except FileNotFoundError:
            pass
    try:
        receipt = safe_message(bridge / "inbox" / (invocation + ".receipt"))
        totals = receipt.get("totals")
        if (
            receipt.get("id") == invocation
            and receipt.get("outcome") == "exit:0"
            and not receipt.get("provisional")
            and isinstance(totals, dict)
            and totals
        ):
            from .budget import money

            return all(isinstance(k, str) and isinstance(v, str) and money(v) >= 0 for k, v in totals.items())
    except FileNotFoundError:
        pass
    return False


def registration(
    invocation,
    ticket,
    bridge,
    shim,
    *,
    enabled,
    owner,
    parent,
    deadline=None,
    allow_remote=False,
    boundary=None,
    supervisor_view=None,
):
    try:
        process = resolve(shim)
    except (OSError, ValueError):
        if not allow_remote:
            raise
        process = None
    if (
        process is None
        and allow_remote
        and isinstance(shim, dict)
        and shim.get("pid")
        and shim.get("start")
        and shim.get("boot")
    ):
        process = dict(remote=shim)
    if process is not None and supervisor_view and process.get("view") and process["view"] != supervisor_view:
        process = dict(remote=shim)
    if process is None:
        raise ValueError("admission requester stopped before identity was recorded")
    return dict(
        version=1,
        id=invocation,
        admission_id=ticket,
        bridge=str(bridge),
        shim=process,
        external=bool(process.get("remote")),
        boundary=boundary,
        owner=owner,
        parent=parent,
        deadline=deadline,
        budgeted=enabled,
        phase="admitted",
        events=[dict(kind="admitted", at=time.time())],
    )


def register(directory, value):
    path = lifecycle_path(directory, value["id"])
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not path.exists() and not (path.parent / "done" / path.name).exists():
        durable(path, value)


def prepare_boundary(bridge):
    boundary = uuid.uuid4().hex
    durable(Path(bridge) / "outbox/active-boundary.json", dict(boundary=boundary))
    return boundary


def record_boundary_stopped(bridge, boundary):
    bridge = Path(bridge)
    durable(
        bridge / "outbox" / ("boundary-" + boundary + ".stopped.json"),
        dict(bridge=bridge.name, boundary=boundary, at=time.time()),
    )


def archive_lifecycle(path, value):
    value["phase"] = "reconciled"
    durable(path, value)
    done = path.parent / "done"
    done.mkdir(exist_ok=True, mode=0o700)
    path.rename(done / path.name)
    for directory in (done, path.parent):
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def evidence_stamp(directory, value):
    inbox = Path(value["bridge"]) / "inbox"
    paths = [inbox / (value["id"] + suffix) for suffix in (".receipt", ".exec-failed", ".no-exec")]
    journals = [usage_path(directory, value["id"], value["bridge"]), usage_path(directory, value["id"])]
    proofs = [
        inbox / (value["id"] + ".terminal"),
        Path(value["bridge"]) / "outbox" / ("boundary-" + str(value.get("boundary")) + ".stopped.json"),
    ]
    return [stat_stamp(p) for p in paths + journals + [p.with_suffix(".jsonl") for p in journals] + proofs]


def reserve_unknown_usage(budget, value, stamp):
    """Unknown remote liveness can enlarge a reserve, never commit expenditure."""
    if value.get("unknown_reserve_stamp") == stamp:
        return
    from .budget_usage import evidence

    with budget.locked():
        sessions = budget.evidence_sessions(budget.current(), value["id"])
    session = sessions.get(value["id"])
    if not session or session["status"] == "settled":
        return
    saved = evidence(budget.directory, session, sessions)
    if not saved:
        return
    with budget.locked():
        state = budget.current()
        session = state["sessions"][value["id"]]
        if session["status"] == "settled":
            return
        known = max(saved["cost"], money(session.get("lower_bound_cost", "0")))
        tail = max(
            money(session["estimate"]),
            budget.estimate(state, session["model"], session["phase"], include_pending=False)[1],
            known,
        )
        reserve = max(
            money(session.get("reserve", session["estimate"])),
            max(money(0), known - money(session.get("cost", "0"))) + tail,
        )
        if money(session.get("reserve", session["estimate"])) < reserve or session["status"] != "provisional":
            budget.append(
                state,
                [
                    budget.accrue(state),
                    dict(
                        type="unresolved",
                        id=value["id"],
                        provisional=True,
                        reserve=str(reserve),
                        lower_bound_cost=str(known),
                        lower_bound_totals=session.get("lower_bound_totals", {}),
                        outcome="remote liveness unknown; token-priced usage plus uncertain tail reserved",
                    ),
                ],
            )
    value["unknown_reserve_stamp"] = stamp


def round_key(owner):
    import hashlib

    return hashlib.sha256(json.dumps(owner, sort_keys=True).encode()).hexdigest() + ".json"


def record_round_end(directory, owner, kind, returncode=None):
    if owner is None:
        return
    path = Path(directory) / "round-exits" / round_key(owner)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    durable(path, dict(owner=owner, kind=kind, returncode=returncode, at=time.time()))


def stat_stamp(path):
    try:
        info = Path(path).stat()
        return [info.st_ino, info.st_mtime_ns, info.st_size]
    except FileNotFoundError:
        return None


def tick(budget, cache=None, stop=None):
    """One restart-safe pass; replay the ledger only when its bytes changed."""
    cache = {} if cache is None else cache
    ledger_stamp = stat_stamp(budget.ledger)
    if cache.get("ledger_stamp") != ledger_stamp or "sessions" not in cache:
        initial = "sessions" not in cache
        try:
            with budget.locked():
                state = budget.current()
                rows = budget.sessions(state, active=True)
                if "sessions" not in cache:
                    rows += budget.sessions(state, settled=True, estimated=True)
                sessions = {session["id"]: session for session in rows}
                for path in (budget.directory / "lifecycles").glob("*.json"):
                    value = state["sessions"].get(path.stem)
                    if value:
                        sessions.setdefault(path.stem, value)
                        if value["status"] == "settled":
                            # Short invocations can start and finish between
                            # minute samples. Remember their final cost before
                            # archiving the launch sidecar, without scanning history.
                            pending = cache.setdefault("live_pending", {})
                            seen = cache.setdefault("live_terminal_seen", {})
                            if path.stem not in seen or seen[path.stem] != value.get("cost"):
                                pending[path.stem] = dict(
                                    cost=value.get("cost"), ledger_sequence=0 if initial else state["seq"]
                                )
                                seen[path.stem] = value.get("cost")
            cache["ledger_available"] = True
        except ACCOUNTING_ERRORS as error:
            # Launch supervision must keep running while ledger reads recover.
            rows, sessions = [], cache.get("sessions", {})
            cache["ledger_available"] = False
            if not isinstance(error, LedgerError):
                ledger_stamp = None  # Retry transient storage errors, not unchanged corrupt bytes.
        for session in rows:
            if session.get("lifecycle"):
                register(budget.directory, session["lifecycle"])
        cache.update(ledger_stamp=ledger_stamp, sessions=sessions)
    errors = cache.setdefault("errors", {})
    paths = list((budget.directory / "lifecycles").glob("*.json"))
    paths.sort(key=lambda path: cache["sessions"].get(path.stem, {}).get("status") != "active")
    # Recovering stopped invocations appends to the ledger and fsyncs, which can take seconds per
    # item on a loaded host. Waiting exec gates give up, so serve them first and between items.
    granted = set()
    grant_launches(budget, granted)
    last_grant = time.monotonic()
    for path in paths:
        if stop is not None and stop.is_set():
            return
        if time.monotonic() - last_grant >= LAUNCH_PASS_SECONDS:
            grant_launches(budget, granted)
            last_grant = time.monotonic()
        if budget.clock() < cache.get("stopped_next_poll", {}).get(path.stem, 0):
            continue
        try:
            recover_invocation(budget, path, cache=cache, session=cache["sessions"].get(path.stem))
            errors.pop(path.stem, None)
        except Exception as error:
            stamp = [str(error), stat_stamp(path), ledger_stamp, stat_stamp(budget.directory / "usage-recovery-mode")]
            if errors.get(path.stem) != stamp:
                print(f"{path.stem}: usage recovery retained for retry: {type(error).__name__}: {error}", flush=True)
                errors[path.stem] = stamp
    remaining = {path.stem for path in paths if path.exists()}
    cache["sessions"] = {
        key: session for key, session in cache["sessions"].items() if session["status"] != "settled" or key in remaining
    }
    cache["live_terminal_seen"] = {
        key: cost for key, cost in cache.get("live_terminal_seen", {}).items() if key in remaining
    }
    try:
        from .activity_live import publish_sessions

        publish_sessions(budget, cache, budget.clock())
    except Exception:
        pass  # Optional reporting never interferes with launch supervision.
    now = budget.clock()
    last_recovery = cache.setdefault("stopped_recovered_at", now)
    try:
        mode = recovery_mode(budget.directory)
    except ValueError:
        mode = None  # Individual launch/recovery errors above retain their diagnostics.
    if now - last_recovery >= 60 and mode == "auto":
        from .budget_recovery import live_identity, recover_stopped, release_no_inference

        cache["stopped_recovered_at"] = now
        try:
            # Refused calls (no API credit) exit with no billable response. Release their
            # reservations by evidence first, so the estimate policy below never charges them.
            released = release_no_inference(
                budget,
                sessions=[s for s in cache.get("sessions", {}).values() if s["status"] == "provisional"],
                cursor=cache.get("no_inference_cursor", 0),
                deadline=time.monotonic() + 2,
            )
            cache["no_inference_cursor"] = released["cursor"]
            if released["sessions"]:
                print(
                    f"released {released['sessions']} exited sessions that observed no usage"
                    f" {released['kinds']} (${released['released_reservation_usd']} reserved)",
                    flush=True,
                )
        except Exception as error:
            message = f"{type(error).__name__}: {error}"
            if errors.get("no-inference") != message:
                print(f"no-inference release retained for retry: {message}", flush=True)
                errors["no-inference"] = message
        rows = [s for s in cache.get("sessions", {}).values() if s["status"] != "settled"]
        # Continue the queue across minute passes; one slow group cannot starve
        # later eligible work. Each proposal runs outside the admission lock.
        start = cache.get("stopped_cursor", 0) % max(1, len(rows))
        deadline = time.monotonic() + 1
        for offset in range(len(rows)):
            s = rows[(start + offset) % len(rows)]
            cache["stopped_cursor"] = start + offset + 1
            if len(s["id"]) != 32 or any(c not in "0123456789abcdef" for c in s["id"]):
                continue
            try:
                if not live_identity(s, now, budget.directory)["live"]:
                    recover_stopped(budget, s["id"])
            except Exception as error:
                message = f"{type(error).__name__}: {error}"
                if errors.get("automatic-" + s["id"]) != message:
                    print(f"{s['id']}: stopped usage policy retained for retry: {message}", flush=True)
                    errors["automatic-" + s["id"]] = message
            if time.monotonic() >= deadline:
                break


def recovery_mode(directory):
    try:
        mode = (Path(directory) / "usage-recovery-mode").read_text().strip()
    except FileNotFoundError:
        mode = "auto"
    if mode not in {"auto", "record-only"}:
        raise ValueError("usage-recovery-mode must contain auto or record-only")
    return mode


def definitely_dead(producer):
    """Retirement requires birth evidence; malformed or unreadable means unknown."""
    if not isinstance(producer, dict) or producer.get("unsupported") or producer.get("remote"):
        return False
    required = ("pid", "boot", "start", "view") if sys.platform == "linux" else ("pid", "boot", "start")
    if sys.platform not in {"linux", "darwin"} or not all(producer.get(key) is not None for key in required):
        return False
    try:
        if sys.platform == "linux" and producer["view"] != os.readlink("/proc/self/ns/pid"):
            return False
        pid = int(producer["pid"])
        if pid <= 0:
            return False
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except (OSError, ValueError, TypeError, KeyError):
        return False
    try:
        observed = identity(pid)
    except (OSError, ValueError, TypeError, KeyError):
        return False
    if any(observed.get(key) != producer[key] for key in ("boot", "start")):
        return True
    try:
        if sys.platform == "linux":
            status = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
            return status in {"Z", "X"}
        from .usage_lifecycle import darwin_process

        return darwin_process(pid)[1] == 5
    except (OSError, ValueError, IndexError):
        return False


def delivery_finished(directory, value):
    if value.get("external") or not definitely_dead(value.get("shim")) or not definitely_dead(value.get("owner")):
        return False
    native, gate = value.get("native"), value.get("gate")
    if value.get("phase") == "stopped" and (not native or not gate):
        return False
    if native and not definitely_dead(native):
        return False
    if gate and not definitely_dead(gate):
        # resolve() persisted the host identity corresponding to this exact
        # gate before granting the permit, even across PID namespaces.
        if not (
            native
            and all(gate.get(k) is not None and gate.get(k) == native.get(k) for k in ("boot", "start", "namespace"))
        ):
            return False
    if definitely_dead(value.get("parent")):
        return True
    try:
        ending = safe_message(Path(directory) / "round-exits" / round_key(value.get("owner")))
        return ending.get("owner") == value["owner"] and ending.get("kind") in {"exit", "signal", "timeout"}
    except (OSError, ValueError):
        return False


def grant_launch(budget, path, value, event):
    """Authorize a waiting exec gate; True when the gate identity changed in memory.

    Gates give up after a deadline, so tick() runs this ahead of slower recovery work too."""
    invocation = value["id"]
    inbox, outbox = Path(value["bridge"]) / "inbox", Path(value["bridge"]) / "outbox"
    changed = False
    launch = inbox / (invocation + ".launch")
    if value["phase"] == "admitted" and launch.exists():
        message = safe_message(launch)
        if message.get("id") != invocation:
            raise ValueError("native launch invocation mismatch")
        if value.get("gate") != message.get("native"):
            value["gate"] = message["native"]
            changed = True
    permit = outbox / (invocation + ".permit")
    # A permit is a second durable copy of the native identity. Rebuilding an
    # admission sidecar must never erase evidence that inference was authorized.
    if value["phase"] == "admitted" and permit.exists():
        permission = safe_message(permit)
        if permission.get("id") != invocation:
            raise ValueError("native permit invocation mismatch")
        value.update(phase="permitted", native=permission.get("native", {"unsupported": True}), gate=permission["gate"])
        event("launch-permitted")
    if (
        value["phase"] == "admitted"
        and launch.exists()
        and alive(value["shim"])
        and session_usage(budget.directory, value)
    ):
        message = safe_message(launch)
        if message.get("id") != invocation:
            raise ValueError("native launch invocation mismatch")
        native = dict(remote=message["native"]) if value.get("external") else resolve(message.get("native"))
        if native is not None and alive(native):
            value.update(phase="permitted", native=native, gate=message["native"])
            event("launch-permitted")
            durable(path, value)  # Identity must survive before the gate can exec.
    if value["phase"] == "permitted" and alive(value["shim"]) and alive(value["native"]):
        permit = outbox / (invocation + ".permit")
        if not permit.exists():
            durable(permit, dict(id=invocation, gate=value["gate"], native=value["native"]))
    return changed


def grant_launches(budget, handled):
    """Serve every admitted host gate that is waiting for its permit; errors are left to recovery.

    Only invocations whose ledger session is still active qualify, as in recover_invocation, which
    archives settled ones without a permit. External (VM) invocations keep their liveness
    bookkeeping in recover_invocation's ordered pass."""
    try:
        recovery_mode(budget.directory)
    except ValueError:
        return  # An invalid policy never permits inference; recover_invocation reports it.
    waiting = []
    for path in (budget.directory / "lifecycles").glob("*.json"):
        if path.stem in handled:
            continue
        try:
            value = read_lifecycle(budget.directory, path.stem)
            if not value or value["phase"] != "admitted" or value.get("external"):
                continue
            bridge = Path(value["bridge"])
            if (bridge / "inbox" / (value["id"] + ".launch")).exists() and not (
                bridge / "outbox" / (value["id"] + ".permit")
            ).exists():
                waiting.append((path, value))
        except Exception:
            continue  # recover_invocation reports the same lifecycle's error on its own pass
    if not waiting:
        return
    try:
        with budget.locked():
            sessions = budget.current()["sessions"]
            active = {path.stem for path, _ in waiting if (sessions.get(path.stem) or {}).get("status") == "active"}
    except ACCOUNTING_ERRORS:
        return  # Without a readable ledger, permits wait for recover_invocation's own checks.
    for path, value in waiting:
        if path.stem not in active:
            continue
        try:
            changed = False

            def event(kind, value=value, **fields):
                nonlocal changed
                if not any(e["kind"] == kind for e in value["events"]):
                    value["events"].append(dict(kind=kind, at=time.time(), **fields))
                    changed = True

            if grant_launch(budget, path, value, event) or changed:
                durable(path, value)
            if value["phase"] == "permitted":
                handled.add(path.stem)
        except Exception:
            continue


def recover_invocation(budget, path, *, cache=None, session=None):
    mode = recovery_mode(budget.directory)
    value = read_lifecycle(budget.directory, path.stem)
    bridge, invocation = Path(value["bridge"]), value["id"]
    inbox = bridge / "inbox"
    stamp = evidence_stamp(budget.directory, value)
    sealed_estimate = (
        mode == "auto"
        and session
        and session["status"] == "settled"
        and value["phase"] in {"stopped", "no-inference"}
        and delivery_finished(budget.directory, value)
    )
    if value["phase"] in {"stopped", "no-inference"} and value.get("recovery_stamp") == stamp:
        if sealed_estimate:
            # Every recorded producer is gone. Preserve all evidence in done/,
            # without polling settled historical lifecycles forever. A producer
            # whose identity/liveness is unknown keeps the late-receipt watch.
            archive_lifecycle(path, value)
            return
        if cache is not None:
            cache.setdefault("stopped_next_poll", {})[invocation] = budget.clock() + 60
        return
    if value.get("unknown_reserve_stamp") == stamp and any(
        e["kind"] == "remote-liveness-unconfirmed" for e in value["events"]
    ):
        return
    if (session and session["status"] == "settled" and session.get("cost_provenance") == "native-reported") or (
        not value["budgeted"] and value["phase"] == "stopped"
    ):
        if session:
            kind = (
                "failed-launch"
                if session.get("outcome") == "launch-failed"
                else "successful-exit"
                if session.get("outcome") == "exit:0"
                else "native-receipt"
            )
            if not any(e["kind"] == kind for e in value["events"]):
                value["events"].append(dict(kind=kind, at=time.time()))
        archive_lifecycle(path, value)
        return
    changed = False

    def event(kind, value=value, **fields):
        nonlocal changed
        if not any(e["kind"] == kind for e in value["events"]):
            value["events"].append(dict(kind=kind, at=time.time(), **fields))
            changed = True

    if grant_launch(budget, path, value, event):
        changed = True
    launch = inbox / (invocation + ".launch")
    round_end = budget.directory / "round-exits" / round_key(value.get("owner"))
    if value.get("owner") and round_end.exists():
        ending = safe_message(round_end)
        event("round-" + ending["kind"], returncode=ending.get("returncode"))
    terminal = inbox / (invocation + ".terminal")
    if terminal.exists():
        message = safe_message(terminal)
        if message.get("id") != invocation:
            raise ValueError("native terminal invocation mismatch")
        event(message["kind"], returncode=message.get("returncode"))
    if not bridge_owner_alive(value.get("owner")):
        event("bridge-death")
    if not alive(value.get("parent")):
        event("parent-death", scope="bridge-parent")
    stopped = (
        external_exit_proved(value)
        if value.get("external")
        else not alive(value["shim"]) and not (value.get("native") and alive(value["native"]))
    )
    if value.get("external") and not stopped:
        event("remote-liveness-unconfirmed")
    journal = session_usage(budget.directory, value) if stopped else None
    has_usage = bool(journal and journal["messages"]) or bool(session and money(session.get("cost", "0")) > 0)
    if stopped:
        event("stopped")
        if value["phase"] == "admitted" and not launch.exists() and not has_usage:
            # No permit was issued, and no future pass may issue one. Even
            # a delayed orphan gate cannot execute inference after this.
            value["phase"] = "no-inference"
            event("failed-launch")
        elif value["phase"] == "permitted":
            value["phase"] = "stopped"
            changed = True
    if changed:
        durable(path, value)
    if cache is not None and not cache.get("ledger_available", True):
        return  # Supervision above still runs; defer ledger work until it is readable.
    if not stopped or not value["budgeted"]:
        if value["budgeted"] and value.get("external") and mode == "auto":
            prior_stamp = value.get("unknown_reserve_stamp")
            reserve_unknown_usage(budget, value, stamp)
            if prior_stamp != value.get("unknown_reserve_stamp"):
                durable(path, value)
        if stopped and not value["budgeted"]:
            archive_lifecycle(path, value)
        return
    if mode == "record-only":
        return
    receipt_path = inbox / (invocation + ".receipt")
    if value.get("recovery_stamp") == stamp or (cache is not None and cache.get(invocation) == stamp):
        return
    if value.get("unrecorded_admit"):
        budget.restore_admission(value["unrecorded_admit"])
    if session and session["status"] == "settled" and session.get("cost_provenance") == "native-reported":
        value["recovery_stamp"] = stamp
        durable(path, value)
        return
    no_exec = False
    proof_path = inbox / (invocation + ".no-exec")
    if proof_path.exists():
        proof = safe_message(proof_path)
        no_exec = proof.get("id") == invocation and proof.get("native") == value.get("gate")
    if no_exec:
        event("contradictory-no-exec-evidence" if has_usage else "failed-launch")
    if (value["phase"] == "no-inference" or no_exec) and not has_usage:
        budget.settle_receipt(dict(id=invocation, totals={invocation: "0"}, outcome="launch-failed"))
    elif receipt_path.exists():
        receipt = safe_message(receipt_path)
        if receipt.get("id") != invocation:
            raise ValueError("native receipt invocation mismatch")
        if receipt.get("outcome") != "launch-failed" or not has_usage:
            budget.settle_receipt(receipt, note="usage supervisor: durable native receipt")
        else:
            event("contradictory-no-exec-evidence")
    budget.recover_usage(invocation, note="usage supervisor: stopped invocation")
    # Missing evidence also retains the admission reserve. Do not keep
    # appending unresolved events on every supervisor pass.
    with budget.locked():
        session = budget.current()["sessions"].get(invocation)
    if session and session["status"] == "active":
        budget.settle(invocation, None, "stopped; missing usage evidence")
    value["recovery_stamp"] = stamp
    durable(path, value)
    if cache is not None:
        cache[invocation] = stamp
        cache.setdefault("stopped_next_poll", {})[invocation] = budget.clock() + 60
    if sealed_estimate:
        archive_lifecycle(path, value)


def ensure_supervisor(directory, *, refresh=False):
    """Called by outer workers and before contexts; restarting replays saved evidence."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    ready = directory / "usage-supervisor.json"
    version = code_version()
    try:
        value = safe_message(ready)
        same_source = value.get("source") == str(Path(__file__).resolve())
        if alive(value["owner"]) and (
            refresh or not value.get("ledger_optional") or same_source and value.get("code_version") != version
        ):
            durable(directory / "usage-supervisor-retire.json", dict(owner=value["owner"], at=time.time()))
            deadline = time.monotonic() + 10
            while alive(value["owner"]) and time.monotonic() < deadline:
                time.sleep(0.05)
        elif alive(value["owner"]) and value.get("protocol") == 1 and time.time() - value["heartbeat"] < 10:
            return
    except (OSError, ValueError, KeyError):
        pass
    from .paths import self_env

    # This process is created by the host bridge/outer worker, never by the
    # copied shim inside an agent sandbox. setsid survives round group teardown.
    with (directory / "usage-supervisor.log").open("ab") as output:
        process = subprocess.Popen(
            [sys.executable, "-m", "tauceti_worker.usage_supervisor", str(directory)],
            env=self_env(),
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=output,
            start_new_session=True,
        )
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            value = safe_message(ready)
            if (
                alive(value["owner"])
                and value.get("protocol") == 1
                and value.get("ledger_optional")
                and time.time() - value["heartbeat"] < 10
            ):
                # Reap duplicate starters which lost the singleton lock.
                threading.Thread(target=process.wait, daemon=True).start()
                return
        except (OSError, ValueError, KeyError):
            pass
        if process.poll() not in (None, 0):
            raise BudgetError("usage supervisor failed to start; see usage-supervisor.log")
        time.sleep(0.05)
    raise BudgetError("usage supervisor unavailable; no inference admitted")


def code_version():
    import hashlib

    names = (
        "usage_supervisor.py",
        "usage_lifecycle.py",
        "usage_accounting.py",
        "budget.py",
        "budget_usage.py",
        "budget_recovery.py",
        "activity_live.py",
    )
    return hashlib.sha256(b"".join(Path(__file__).with_name(name).read_bytes() for name in names)).hexdigest()


def run(directory):
    budget = Budget(Path(directory))
    with (budget.directory / "usage-supervisor.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        stop = threading.Event()
        version = code_version()
        owner = identity()

        def heartbeat():
            while not stop.is_set():
                try:
                    try:
                        retirement = safe_message(budget.directory / "usage-supervisor-retire.json")
                    except FileNotFoundError:
                        retirement = {}
                    if retirement.get("owner") == owner or code_version() != version:
                        stop.set()  # Let the next new-launch check load current code.
                        return
                    durable(
                        budget.directory / "usage-supervisor.json",
                        dict(
                            owner=owner,
                            heartbeat=time.time(),
                            code_version=version,
                            protocol=1,
                            ledger_optional=True,
                            source=str(Path(__file__).resolve()),
                        ),
                    )
                except OSError:
                    stop.set()
                    return
                stop.wait(1)

        monitor = threading.Thread(target=heartbeat, daemon=True)
        monitor.start()
        cache = {}
        original_directory = budget.directory.stat().st_ino
        try:
            while (
                not stop.is_set() and budget.directory.exists() and budget.directory.stat().st_ino == original_directory
            ):
                try:
                    tick(budget, cache=cache, stop=stop)
                except Exception as error:
                    message = f"usage recovery retained for retry: {type(error).__name__}: {error}"
                    if cache.get("last_error") != message:
                        print(message, flush=True)
                        cache["last_error"] = message
                stop.wait(0.5)
        finally:
            stop.set()
            monitor.join()


if __name__ == "__main__":
    run(sys.argv[1])
