"""tauceti_worker.identity — what a worker does when a forge refuses its configured identity.

`pin_github_account` (GitHub) and `verify_forgejo_identity` (a Forgejo source) raise `Halted` for an
account other than the configured one, or a GitHub account reported suspended or locked. The record
written here stops every later start under the same worker id until a person has read it and run
`tauceti work --worker-id ID --clear-halt`, or `tauceti workers clear-halt ID` for a managed worker.

A rejected credential (HTTP 401, or any Forgejo 403, which cannot be told apart from a missing token
scope) raises `AuthenticationWait` instead: `await_credentials` rechecks with backoff and resumes the
worker once the forge accepts a credential, with nothing to clear.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from .config import AuthenticationWait, Die, Halted, log, sanitize_wid, worker_state_root
from .constants import AUTH_WAIT_BASE, AUTH_WAIT_MAX
from .runtime_status import atomic_json, read_json, report_runtime

IDENTITY_MISMATCH = "identity-mismatch"
INVALID_CREDENTIALS = "invalid-credentials"
ACCOUNT_HALT = "account-halt"
FORBIDDEN = "forbidden"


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
