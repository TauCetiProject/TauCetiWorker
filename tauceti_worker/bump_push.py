"""Route an automatic Mathlib bump's pushes through the queue service when this account cannot push.

Fleet accounts have triage on the content repository, so they cannot push the review bot's
`bump-mathlib/*` branches. With `TAUCETI_BUMP_PUSH_SERVICE` set to the queue service's URL, the survey
tends automatic bump PRs anyway, and the branch claim exports the variables below so that
`git-safe-push` stages the commit on this account's own fork and asks the service (`POST
/bump-push`, docs/queue/bump-push.md) to fast-forward the bump branch with the queue's GitHub App.
The service, not this worker, decides whether the update is allowed.

Unset, nothing changes. An account that can push directly keeps pushing directly.
"""

from __future__ import annotations

import os
import re

from .constants import BUMP_HEAD_PREFIX, TAUCETI

ENV = "TAUCETI_BUMP_PUSH_SERVICE"
# What `git-safe-push` reads; cleared whenever a branch claim ends or another branch is claimed.
PUSH_ENV = (
    "TAUCETI_PUSH_SERVICE",
    "TAUCETI_PUSH_STAGING",
    "TAUCETI_PUSH_STAGING_REPOSITORY",
    "TAUCETI_PUSH_PR",
    "TAUCETI_PUSH_REPOSITORY",
)


def service() -> str:
    """The configured queue service URL, or "" when bump pushes are not routed."""
    url = os.environ.get(ENV, "").strip().rstrip("/")
    return url if re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]+)?(?:/[A-Za-z0-9._/-]*)?", url) else ""


class Unavailable(Exception):
    """A routed bump push is needed, but this account's fork could not be resolved."""


# Appended to every routed bump round's prompt: the service accepts only descendants of the head.
PROMPT = (
    "\nPushes to this bump branch go through the queue service, which accepts only commits that descend "
    "from the head you started from or last pushed, and files outside `TauCeti/` that match the branch or current "
    "main. When you integrate main, use `git merge origin/main`, never `git rebase`; this overrides any "
    "earlier statement that rebasing is fine. Do not change the pins, `.github/`, the lakefile or any file "
    "outside `TauCeti/` yourself.\n"
)


def routed() -> bool:
    """Whether this round's branch claim routes its pushes through the service."""
    return bool(os.environ.get("TAUCETI_PUSH_SERVICE"))


def clear() -> None:
    for name in PUSH_ENV:
        os.environ.pop(name, None)


def environment(pr: int, refname: str, owner: str, repo: str) -> dict[str, str]:
    """The `git-safe-push` variables for a routed bump push of this branch, or {} to push directly."""
    url = service()
    if not url or f"{owner}/{repo}" != TAUCETI or not refname.startswith(BUMP_HEAD_PREFIX):
        return {}
    from .github import can_push, ensure_fork, me

    if can_push(TAUCETI) is True:
        return {}
    try:
        fork, login = ensure_fork(), me()
    except Exception as error:  # noqa: BLE001 - Die and transport errors alike: decline before any agent runs
        raise Unavailable(f"no fork to stage bump pushes on: {error}") from error
    if not login or fork.split("/", 1)[0].lower() != login.lower():
        # The service fetches only from the caller's own repository (an organisation's TAUCETI_FORK is not).
        raise Unavailable(f"the fork {fork} is not owned by {login or 'this account'}")
    return {
        "TAUCETI_PUSH_SERVICE": url,
        "TAUCETI_PUSH_STAGING": f"https://github.com/{fork}",
        "TAUCETI_PUSH_STAGING_REPOSITORY": fork,
        "TAUCETI_PUSH_PR": str(pr),
        "TAUCETI_PUSH_REPOSITORY": TAUCETI,
    }
