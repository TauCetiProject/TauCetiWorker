"""tauceti_worker.identity — what a worker does when a forge refuses its configured identity.

`pin_github_account` (GitHub) and `verify_forgejo_identity` (a Forgejo source) raise `Halted` for an
account other than the configured one, or a GitHub account reported suspended or locked. The record
written here stops every later start under the same worker id until a person has read it and run
`tauceti work --worker-id ID --clear-halt`, or `tauceti workers clear-halt ID` for a managed worker.

A rejected credential (HTTP 401, or any Forgejo 403, which cannot be told apart from a missing token
scope) raises `AuthenticationWait` instead: `await_credentials` rechecks with backoff and resumes the
worker once the forge accepts a credential, with nothing to clear.

A loop's round also sends its halt to the loop over a pipe (`HALT_CHANNEL`), so the loop stops on the
verdict itself even when the record could not be written.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
import time
from pathlib import Path

from .config import AuthenticationWait, Die, Halted, log, sanitize_wid, worker_state_root
from .constants import AUTH_WAIT_BASE, AUTH_WAIT_MAX
from .runtime_status import atomic_json, read_json, report_runtime

IDENTITY_MISMATCH = "identity-mismatch"
INVALID_CREDENTIALS = "invalid-credentials"
ACCOUNT_HALT = "account-halt"
FORBIDDEN = "forbidden"

# The descriptor of the pipe a loop passes its round for a halt verdict (see `send_halt`).
HALT_CHANNEL = "TAUCETI_HALT_FD"
_halt_channel: int | None = None


def halt_file() -> Path | None:
    """This worker's halt record, or None while it has no id (an auto-assigned slot is chosen later)."""
    wid = os.environ.get("TAUCETI_WORKER_ID")
    return worker_state_root() / sanitize_wid(wid) / "halt.json" if wid else None


def write_halt(path: Path | None, halt: Halted) -> None:
    if path is None:
        return
    record = {
        "reason": halt.reason,
        "forge": halt.forge,
        "detail": str(halt),
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    try:
        atomic_json(path, record)
    except OSError as error:
        log(f"could not record the halt at {path}: {error}")


def take_halt_channel() -> None:
    """In a loop's round, keep the pipe the loop passed for a halt verdict.

    The variable is removed and the descriptor made non-inheritable, so the round's own children, an
    agent among them, can neither write to the pipe nor take an unrelated descriptor for it.
    """
    global _halt_channel
    raw = os.environ.pop(HALT_CHANNEL, None)
    if raw is None:
        return
    try:
        fd = int(raw)
        if not stat.S_ISFIFO(os.fstat(fd).st_mode):
            return
        os.set_inheritable(fd, False)
    except (ValueError, OSError):
        return
    _halt_channel = fd


def send_halt(halt: Halted) -> None:
    """Tell the loop running this round that it halted, whether or not the record could be written."""
    if _halt_channel is None:
        return
    # One write well under PIPE_BUF, so the loop reads all of it or nothing.
    verdict = {"reason": halt.reason, "detail": str(halt)[:2000]}
    with contextlib.suppress(OSError):
        os.write(_halt_channel, json.dumps(verdict).encode())


def receive_halt(fd: int) -> Halted | None:
    """The halt a finished round sent on `fd`, or None if it sent none. Never waits."""
    os.set_blocking(fd, False)
    try:
        verdict = json.loads(os.read(fd, 8192))
        return Halted(str(verdict["reason"]), str(verdict["detail"]))
    except (OSError, ValueError, TypeError, KeyError):
        return None


def refuse_if_halted(path: Path | None) -> None:
    if path is None or not path.exists():
        return
    record = read_json(path)
    wid = path.parent.name
    clear = (
        f"tauceti workers clear-halt {wid}"
        if os.environ.get("TAUCETI_MANAGED") == "1"
        else f"tauceti work --worker-id {wid} --clear-halt"
    )
    raise Halted(
        str(record.get("reason") or "unreadable"),
        f"halted at {record.get('at')}: {record.get('detail')} — resolve it, then run `{clear}` ({path})",
    )


def clear_halt(path: Path) -> int:
    """Show the record before removing it, so clearing follows reading."""
    if not path.exists():
        print(f"no halt file at {path}")
        return 0
    print(path.read_text().rstrip("\n"))
    path.unlink()
    print(f"cleared {path}")
    return 0


def await_credentials(account: str | None, wait: AuthenticationWait) -> str | None:
    """Recheck every configured identity with backoff until the forges accept them; return the GitHub login.

    GitHub's credential is looked up afresh each time (`gh`'s stored login, or the token the worker
    was launched with), so logging in again resumes the worker; a Forgejo token file is reread. A
    wrong account or a suspended one found on the way records a halt and raises `Halted`.
    """
    from .github import pin_github_account
    from .worker_sources import verify_forgejo_identity

    attempt = 0
    while True:
        nap = min(AUTH_WAIT_BASE << min(attempt, 10), AUTH_WAIT_MAX)
        log(f"{wait.forge}: {wait} — rechecking the credential in {nap}s")
        report_runtime(
            "waiting-auth",
            detail=str(wait),
            auth_reason=wait.reason,
            next_action_at=time.time() + nap,
            phase=None,
            failure_reason=None,
            failure_code=None,
            failure_log=None,
        )
        time.sleep(nap)
        attempt += 1
        try:
            login = pin_github_account(account, wait_for_reset=True, recheck=True, fresh=True) if account else None
            if verify_forgejo_identity() is False:
                log("Forgejo credential recheck unanswered")
                continue
        except AuthenticationWait as again:
            wait = again
            continue
        except Halted as halt:
            write_halt(halt_file(), halt)
            raise
        except Die as error:
            # An outage says nothing about the rejected credential; keep waiting on it.
            log(f"credential recheck unanswered: {error}")
            continue
        log(f"{wait.forge}: credential accepted; resuming")
        report_runtime(auth_reason=None, next_action_at=None)
        return login
