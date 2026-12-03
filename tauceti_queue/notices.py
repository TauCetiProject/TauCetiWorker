"""What the merge queue tells a pull request about its progress (decision 263).

Two kinds of text, both off until their settings are switched on:

- `status_body`: the one status comment per approved head (input), upserted by its marker and
  rendered from the store's current state each time it is published, so a retried or reordered
  outbox entry can never show an older state. It is posted when a person approves a head (the
  acknowledgement of `bors r+`) or when the head enters staging, and edited as it moves: a push
  while it is a batch member, landing, leaving a batch, withdrawal while it waits
  (`status_notices_enabled`).
- `approve_refusal` and `withdraw_reply`: the replies `commands.run_comment` posts when an approval
  is refused or an `r-`/`cancel` is applied or refused (`command_replies_enabled`).

Usernames are written without `@`, so a notice never pings anyone.
"""

from __future__ import annotations

from typing import Any

STATUS_MARKER = "status:{source_pr}:{input_id}"
DEFAULT_PROGRESS_URL = "https://ci-data.taucetiproject.org/queue/pr/{number}"
PREFIX = "**Merge queue (gerat):**"
# Said in the status comment of a head approved with a `bors` command (`commands.MIGRATION_HINT`).
MIGRATION_HINT = (
    "We have migrated off the old Bors merge queue to a custom one, gerat. In future, please use `gerat` "
    "instead of `bors` for merge queue commands, for example `gerat r+`."
)
TRIGGER = "bors"

WAITING_WITHDRAWALS = {
    "head-changed": "a new commit was pushed. Approve the new head once its review is green",
    "unapproved": "it was unapproved (`gerat r-`)",
    "cancelled": "it was cancelled (`gerat cancel`)",
    "review-unsafe": "the newest AI scoreboard for this head is not all-green",
    "closed": "the pull request was closed",
    "draft": "the pull request was converted to a draft",
    "merged-externally": "the pull request was merged outside the queue",
    "superseded-by-new-approval": "a newer head was approved",
}

APPROVAL_REFUSALS = {
    "head-mismatch": "the head moved while the command was being read. Approve again on the current head",
    "closed": "this pull request is closed",
    "draft": "this pull request is a draft",
    "base-branch": "this pull request does not target `main`",
    "head-unavailable": "the queue could not fetch this head; try again shortly",
    "admission-paused": "admission from Forgejo is paused",
}


def short(sha: str | None) -> str:
    return (sha or "")[:7]


def progress_url(template: str | None, number: Any, *, forge: str = "github") -> str:
    template = template or DEFAULT_PROGRESS_URL
    try:
        url = template.format(number=int(number), forge=forge)
    except (KeyError, IndexError, ValueError):
        template, url = DEFAULT_PROGRESS_URL, DEFAULT_PROGRESS_URL.format(number=int(number))
    if forge != "github" and "{forge}" not in template:
        # The published PR records are keyed by number alone; the page says what it can about Forgejo.
        url += ("&" if "?" in url else "?") + f"forge={forge}"
    return url


def _batch_place(view: dict[str, Any]) -> str:
    batch = view["batch"]
    if batch["state"] == "head":
        return "It is being tested now."
    ahead = [str(b) for b in view.get("ahead") or []]
    head = view.get("head_batch_id")
    if not ahead:
        return "It is next to be tested."
    if len(ahead) == 1:
        testing = ", which is being tested now" if head is not None and ahead[0] == str(head) else ""
        return f"It is next after batch {ahead[0]}{testing}."
    listed = ", ".join(ahead[:-1]) + f" and {ahead[-1]}"
    testing = f" Batch {head} is being tested now." if head is not None else ""
    return f"It is expected to follow batches {listed}.{testing}"


def status_body(view: dict[str, Any]) -> str:
    """`_status_text`, plus the migration hint while a head approved by a `bors` command is live."""
    text = _status_text(view)
    command = str(view["input"].get("command") or "")
    if (
        command.lower().startswith(TRIGGER + " ")
        and view.get("final") is None
        and view["input"]["state"] != "cancelled"
    ):
        text += "\n\n" + MIGRATION_HINT
    return text


def _status_text(view: dict[str, Any]) -> str:
    """The status comment for one input. `view` carries: `url`; `input` (`head`, `state`, `reason`,
    `actor`, `command`, `human`); `final` (None, `landed`, `removed`); `landed_sha`; `batch` (`id`,
    `lane`, `size`, `state`) when the input is or was a member; `ahead` (batch ids) and
    `head_batch_id`; `moved_head` (the live head when a push followed insertion)."""
    item = view["input"]
    head = short(item["head"])
    link = f"Live progress: {view['url']}"
    batch = view.get("batch")
    final = view.get("final")
    if final == "landed":
        where = f" in batch {batch['id']}" if batch else ""
        landed = f" as `{short(view.get('landed_sha'))}`" if view.get("landed_sha") else ""
        return f"{PREFIX} landed{where}{landed}. See the landing comment below."
    if final == "removed":
        where = f" batch {batch['id']}" if batch else " the merge queue"
        return f"{PREFIX} `{head}` left{where} without landing. See the comment below."
    if item["state"] == "inserted" and batch:
        lane = "control-file lane, " if batch.get("lane") == "control" else ""
        size = int(batch.get("size") or 0)
        noun = "pull request" if size == 1 else "pull requests"
        lines = [
            f"{PREFIX} `{head}` is in staging batch {batch['id']} ({lane}{size} {noun}). {_batch_place(view)}",
            link,
            "",
            f"Exactly `{head}` lands. Commits pushed after it do not; open a follow-up pull request for them.",
        ]
        moved = view.get("moved_head")
        if moved and moved != item["head"]:
            lines += [
                "",
                f"**The head is now `{short(moved)}`, but batch {batch['id']} holds `{head}`.** Commits pushed "
                "since then will not land with this batch. Open a follow-up pull request with them once this one lands.",
            ]
        return "\n".join(lines)
    if item["state"] == "cancelled":
        why = WAITING_WITHDRAWALS.get(item.get("reason") or "", f"the merge queue withdrew it (`{item.get('reason')}`)")
        left = f", and it left staging batch {view['left_batch']}" if view.get("left_batch") else ""
        return f"{PREFIX} the approval of `{head}` was withdrawn: {why}{left}."
    who = item.get("actor")
    command = item.get("command")
    by = f"{who} approved `{head}`" + (f" (`{command}`)" if command else "") if who else f"`{head}` was approved"
    return "\n".join(
        [
            f"{PREFIX} {by}. It waits for a staging batch.",
            link,
            "",
            "A push before it enters a batch withdraws this approval.",
        ]
    )


def approve_refusal(result: dict[str, Any], url: str) -> str | None:
    """The reply to a refused `bors r+`, or None when it was accepted."""
    if not result or result.get("accepted"):
        return None
    reason = str(result.get("reason") or "")
    if reason == "member":
        row = result.get("input") or {}
        batch = row.get("batch_id")
        head = short(row.get("head_sha"))
        return (
            f":-1: {TRIGGER} did not run `{TRIGGER} r+`: this pull request is already in staging batch {batch} at "
            f"`{head}`, and a batch's membership is fixed. That revision is what lands. Commits pushed after it "
            f"will not land with it; open a follow-up pull request for them once this one lands.\n"
            f"Live progress: {url}"
        )
    if reason.startswith("blocked-label: "):
        labels = ", ".join(f"`{label.strip()}`" for label in reason[len("blocked-label: ") :].split(","))
        shown = f"this pull request carries {labels}, which blocks merging"
    elif reason.startswith("fetch-failed"):
        shown = "the queue could not read this pull request from GitHub; try again shortly"
    else:
        shown = APPROVAL_REFUSALS.get(reason, f"the merge queue refused it (`{reason}`)")
    return f":-1: {TRIGGER} did not run `{TRIGGER} r+`: {shown}."


def withdraw_reply(typed: str, result: dict[str, Any] | None, url: str) -> str | None:
    """The reply to `bors r-` or `bors cancel`."""
    if not isinstance(result, dict):
        return None
    if result.get("withdrawn"):
        head = short(result.get("head"))
        what = f"Approval of `{head}`" if head else "Approval"
        left = f"staging batch {result['batch_id']} and " if result.get("batch_id") else ""
        return f":ok_hand: {what} withdrawn; this pull request has left {left}the merge queue."
    if result.get("reason") == "member":
        batch = result.get("batch_id")
        head = short(result.get("head"))
        where = f"staging batch {batch}" if batch else "a staging batch"
        lands = f" as `{head}`" if head else ""
        why = str(result.get("why") or "sealed")
        if why in ("sealed", "emergency"):
            return (
                f":-1: {TRIGGER} did not run `{TRIGGER} {typed}`: this pull request is in {where}, which is sealed "
                f"(or being tested), so its membership is fixed, and it will land{lands} if the batch passes. "
                f"To keep it out, ask a repository admin.\nLive progress: {url}"
            )
        return (
            f":-1: {TRIGGER} did not run `{TRIGGER} {typed}`: this pull request is in {where}, which the merge queue "
            f"is working on right now, so it could not be taken out. Try again in a few minutes.\nLive progress: {url}"
        )
    return (
        f":-1: {TRIGGER} did not run `{TRIGGER} {typed}`: this pull request has no approval waiting in the merge queue."
    )
