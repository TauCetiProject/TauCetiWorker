"""Freshness check of the Forgejo backups on the receiver (services/forgejo-backup/README.md).

urd pushes one encrypted backup a night into `~/.local/share/tauceti-forgejo-backup/archive` on
tauchonki2 (`services/forgejo-backup/receive.py`); chungus2, which holds the private key, restore-tests
the newest one weekly and writes `restore-test.json` beside the archive. This check runs hourly on
the receiver (`tauceti-queue-forgejo-backup-check.timer`, installed by install-monitoring.sh), so it
still fires when urd, its timer, the network or the push dies. It finds a problem when:

- there is no backup, or the newest is older than `--max-age-hours` (36);
- the newest backup's age header is malformed (decrypting needs the key, which is not here);
- the newest is under `--min-ratio` (half) of the previous one's size, or under `--min-bytes`;
- the restore test failed, or its result is missing or older than `--restore-max-age-days` (8).

Problems go to a human through the queue's progress-alert path: the Zulip configuration
`TAUCETI_QUEUE_PROGRESS_ALERT_ZULIP_CONFIG` names in `~/.config/tauceti-queue/monitoring-environment`
(`escalation.progress_notifier_from_environment`, the bot's direct message to the operator, as for
the publisher's outage alert). One alert per incident, a reminder every `--reminder-hours` (24) while
it lasts or when a new kind of problem joins it, and one recovery message. Undelivered messages stay
in `check-state.json` and are retried, reconciled by their marker, on the next run.

Every run writes `status.json` (the newest backup, its age and size, the restore test, the
problems) for the health script. `--dry-run` prints the message a run would send and writes nothing.

Exit status: 0 healthy; 1 a problem (the unit shows failed until it clears); 2 bad usage.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import stat
import sys
import time
from pathlib import Path

from tauceti_queue.escalation import PROGRESS_ALERT_CONFIG_ENV, progress_notifier_from_environment, quote

ROOT = Path("~/.local/share/tauceti-forgejo-backup").expanduser()
NAME_RE = re.compile(r"^forgejo-(\d{8}T\d{6}Z)\.tar\.zst\.age$")
_B64 = re.compile(rb"^[A-Za-z0-9+/]*$")
HEADER_BYTES = 65536
AGE_MAGIC = b"age-encryption.org/v1\n"


def backup_time(name: str) -> float | None:
    """When the backup NAME was taken (epoch seconds), or None when NAME is not a backup's name."""
    match = NAME_RE.match(name)
    if not match:
        return None
    try:
        return dt.datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.UTC).timestamp()
    except ValueError:
        return None


def check_age_header(head: bytes, total_size: int) -> str | None:
    """None when `head` (the first bytes of a file of `total_size` bytes) starts a well-formed age v1
    file with an X25519 recipient and room for a payload; otherwise what is wrong. A copy of
    services/forgejo-backup/receive.py's check (which refuses such a file on arrival; this catches
    damage after it), kept identical by tests/forgejo_backup.py."""
    if not head.startswith(AGE_MAGIC):
        return "not an age v1 file"
    pos = len(AGE_MAGIC)
    stanzas = x25519 = 0
    while True:
        end = head.find(b"\n", pos)
        if end < 0:
            return "age header is truncated or too long"
        line = head[pos:end]
        pos = end + 1
        if line.startswith(b"--- "):
            mac = line[4:]
            if len(mac) != 43 or not _B64.match(mac):
                return "age header MAC line is malformed"
            break
        if not line.startswith(b"-> "):
            return "age header has an unexpected line"
        args = line[3:].split(b" ")
        if not args or not args[0]:
            return "age stanza has no type"
        stanzas += 1
        if args[0] == b"X25519":
            if len(args) != 2 or len(args[1]) != 43 or not _B64.match(args[1]):
                return "age X25519 stanza is malformed"
            x25519 += 1
        # The stanza body: base64 lines of 64 characters, ended by a shorter one (possibly empty).
        while True:
            end = head.find(b"\n", pos)
            if end < 0:
                return "age header is truncated or too long"
            body = head[pos:end]
            pos = end + 1
            if len(body) > 64 or not _B64.match(body):
                return "age stanza body is malformed"
            if len(body) < 64:
                break
    if not stanzas or not x25519:
        return "age header has no X25519 recipient"
    # A 16-byte nonce, then at least one chunk with its 16-byte tag.
    if total_size - pos < 32:
        return "age file has no payload"
    return None


def _hours(seconds: float) -> str:
    return f"{seconds / 3600:.1f} h"


def _mib(size: int) -> str:
    return f"{size / 1024**2:.1f} MiB"


def assess(root: Path, now: float, args: argparse.Namespace) -> dict:
    """The status record: the newest backups, the restore test and the list of problems."""
    archive = root / "archive"
    backups = []
    problems: list[dict] = []
    try:
        names = [p.name for p in archive.iterdir()] if archive.is_dir() else []
    except OSError as error:
        names = []
        problems.append({"kind": "unreadable", "text": f"cannot list {archive}: {error}"})
    for name in names:
        taken = backup_time(name)
        if taken is None:
            continue
        try:  # the receiver may prune a file between the listing and here
            info = (archive / name).lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode):
            backups.append((taken, name, info.st_size))
    backups.sort()
    status: dict = {
        "checked_at": now,
        "copies": len(backups),
        "total_bytes": sum(b[2] for b in backups),
        "max_age_hours": args.max_age_hours,
    }
    if not backups:
        problems.append({"kind": "missing", "text": f"no backup in {archive}"})
    else:
        taken, name, size = backups[-1]
        status["newest"] = {
            "name": name,
            "created_at": taken,
            "age_hours": round((now - taken) / 3600, 2),
            "size": size,
        }
        if taken > now + 3600:
            problems.append({"kind": "future", "text": f"the newest backup, {name}, is dated in the future"})
        if now - taken > args.max_age_hours * 3600:
            problems.append(
                {
                    "kind": "stale",
                    "text": f"the newest backup, {name}, is {_hours(now - taken)} old (limit {args.max_age_hours:g} h)",
                }
            )
        try:
            with (archive / name).open("rb") as stream:
                header_problem = check_age_header(stream.read(HEADER_BYTES), size)
        except OSError as error:
            header_problem = f"cannot read it ({error})"
        if header_problem:
            problems.append({"kind": "header", "text": f"{name} fails the age header check: {header_problem}"})
        if size < args.min_bytes:
            problems.append({"kind": "small", "text": f"{name} is only {size} bytes"})
        if len(backups) > 1:
            previous = backups[-2][2]
            status["previous_size"] = previous
            if size < previous * args.min_ratio:
                problems.append(
                    {
                        "kind": "small",
                        "text": f"{name} is {_mib(size)}, under {args.min_ratio:g} of the previous backup's {_mib(previous)}",
                    }
                )
    restore = _load(root / "restore-test.json")
    if restore:
        status["restore_test"] = {k: restore.get(k) for k in ("tested_at", "archive", "ok", "error", "counts")}
    tested = _parse_time(restore.get("tested_at")) if restore else None
    if not restore or tested is None:
        problems.append({"kind": "restore-missing", "text": "no restore test result from chungus2 (restore-test.json)"})
    else:
        if not restore.get("ok"):
            problems.append(
                {
                    "kind": "restore-failed",
                    "text": f"the restore test of {restore.get('archive')} at {restore.get('tested_at')} failed: "
                    f"{quote(str(restore.get('error')), 400)}",
                }
            )
        if now - tested > args.restore_max_age_days * 86400:
            problems.append(
                {
                    "kind": "restore-stale",
                    "text": f"the last restore test ran {(now - tested) / 86400:.1f} days ago "
                    f"(limit {args.restore_max_age_days:g}); is tauceti-forgejo-restore-test.timer running on chungus2?",
                }
            )
    status["problems"] = problems
    status["ok"] = not problems
    return status


def _parse_time(value) -> float | None:
    try:
        return dt.datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return None


def _load(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _save(path: Path, value: dict) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(value, stream, indent=1, sort_keys=True)
        stream.write("\n")
    os.replace(temporary, path)


def plan_messages(state: dict, status: dict, now: float, reminder_hours: float, label: str = "") -> list[dict]:
    """The messages this run adds (and updates `state["incident"]` to match). An incident alerts when
    it opens, again every `reminder_hours`, and again when a kind of problem the previous run did not
    see appears."""
    problems = status["problems"]
    incident = state.get("incident")
    footer = (
        "\n\nArchive: tauchonki2 `~/.local/share/tauceti-forgejo-backup/archive`. "
        "Runbook: TauCetiWorker `services/forgejo-backup/README.md`."
    )
    if problems:
        kinds = sorted({p["kind"] for p in problems})
        if incident:
            new = set(kinds) - set(incident.get("active", ()))
            incident["active"] = kinds
            if not new and now - incident["alerted_at"] < reminder_hours * 3600:
                return []
        since = incident["since"] if incident else now
        number = incident["alerts"] if incident else 0
        state["incident"] = {"since": since, "active": kinds, "alerted_at": now, "alerts": number + 1}
        heading = (
            "Forgejo database backup needs attention"
            if not incident
            else "Forgejo database backup still needs attention"
        )
        body = "\n".join(f"- {p['text']}" for p in problems)
        started = dt.datetime.fromtimestamp(since, dt.UTC).strftime("%Y-%m-%d %H:%M UTC")
        marker = f"tauceti-forgejo-backup-alert-{int(since)}-{number}"
        content = f"{label}**{heading}** (since {started})\n\n{body}{footer}\n\nAlert ID: {marker}"
        return [{"marker": marker, "content": content}]
    if incident:
        state.pop("incident")
        marker = f"tauceti-forgejo-backup-recovered-{int(incident['since'])}"
        newest = status.get("newest", {})
        content = (
            f"{label}**Forgejo database backup recovered**\n\n"
            f"The newest backup, {newest.get('name')}, is {newest.get('age_hours')} h old and passes the checks."
            f"\n\nAlert ID: {marker}"
        )
        return [{"marker": marker, "content": content}]
    return []


def deliver(state: dict, notifier) -> None:
    """Send the outbox in order; what is not delivered (no notifier, or a failure) stays for the next
    run, so fixing the configuration delivers the alerts it missed."""
    outbox = state.get("outbox", [])
    while outbox:
        message = outbox[0]
        print(
            f"forgejo backup check: alert {message['marker']}: " + message["content"].replace("\n", " "),
            file=sys.stderr,
        )
        if notifier is None:
            print(
                f"forgejo backup check: {len(outbox)} alert(s) not delivered: {PROGRESS_ALERT_CONFIG_ENV} "
                "is unset or unusable in ~/.config/tauceti-queue/monitoring-environment",
                file=sys.stderr,
            )
            return
        try:
            receipt = notifier.send(message["marker"], message["content"], reconcile=True)
        except Exception as error:  # noqa: BLE001 - delivery is retried next run
            print(
                f"forgejo backup check: alert delivery failed ({type(error).__name__}); retrying next run",
                file=sys.stderr,
            )
            break
        print(f"forgejo backup check: delivered {message['marker']} ({receipt})", file=sys.stderr)
        outbox.pop(0)
    if not outbox:
        state.pop("outbox", None)


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m tauceti_queue.forgejo_backup", description=__doc__.split("\n\n")[0]
    )
    parser.add_argument("command", choices=["check"])
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--max-age-hours", type=float, default=36)
    parser.add_argument("--min-ratio", type=float, default=0.5)
    parser.add_argument("--min-bytes", type=int, default=1024 * 1024)
    parser.add_argument("--restore-max-age-days", type=float, default=8)
    parser.add_argument("--reminder-hours", type=float, default=24)
    parser.add_argument(
        "--dry-run", action="store_true", help="print the message this run would send; send and write nothing"
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, *, clock=time.time, notifier_factory=progress_notifier_from_environment) -> int:
    args = parse_args(argv)
    now = clock()
    status = assess(args.root, now, args)
    state = _load(args.root / "check-state.json")
    if args.dry_run:
        messages = plan_messages(state, status, now, args.reminder_hours, label="[dry run] ")
        print(json.dumps(status, indent=1, sort_keys=True))
        for message in messages:
            print(f"--- would send ({message['marker']}):\n{message['content']}")
        if not messages:
            print("--- would send nothing")
        return 0 if status["ok"] else 1
    state.setdefault("outbox", []).extend(plan_messages(state, status, now, args.reminder_hours))
    # Persisted before any send, so a message Zulip accepted is reconciled by its marker, never re-planned.
    args.root.mkdir(parents=True, exist_ok=True)
    _save(args.root / "check-state.json", state)
    try:
        notifier = notifier_factory()
    except (OSError, ValueError) as error:
        print(f"forgejo backup check: alert configuration unusable ({error}); journal only", file=sys.stderr)
        notifier = None
    deliver(state, notifier)
    _save(args.root / "check-state.json", state)
    _save(args.root / "status.json", status)
    summary = status.get("newest") or {}
    print(
        f"forgejo backup check: {'ok' if status['ok'] else 'PROBLEM'}: newest {summary.get('name')} "
        f"{summary.get('age_hours')} h old, {summary.get('size')} bytes, {status['copies']} copies; "
        + "; ".join(p["text"] for p in status["problems"]),
        file=sys.stderr,
    )
    return 0 if status["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
