#!/usr/bin/env python3
"""Receive one encrypted Forgejo backup from urd and prune old ones (services/forgejo-backup/README.md).

This is the forced command of urd's push key in kim's `~/.ssh/authorized_keys` on tauchonki2:

    restrict,from="54.39.100.138,2607:5300:203:378a::",command="/usr/bin/env python3 -I /home/kim/.local/share/tauceti-forgejo-backup/bin/receive.py" ssh-ed25519 AAAA... tauceti-forgejo-backup@urd

The key can do exactly one thing: `store NAME SIZE SHA256` (from `SSH_ORIGINAL_COMMAND`) with the
archive on standard input. NAME must look like `forgejo-YYYYMMDDTHHMMSSZ.tar.zst.age`, with a time
within the last day by this host's clock (retention goes by it); the archive
is written only under `archive/` of the backup root, checked (exact size, SHA-256, a well-formed
age v1 header with an X25519 recipient), then renamed into place. It cannot read, list, overwrite
or delete anything else. Storing a name that already exists with the same content succeeds again
(a retry whose first answer was lost); with other content it fails.

After a store, copies outside the retention window are removed: the newest copy of each of the
14 most recent days and of the 8 most recent ISO weeks is kept, and the newest copy always.

Stdlib only: install-monitoring.sh copies it to a fixed path, because a forced command cannot
follow the queue's release directories. `tauceti_queue/forgejo_backup.py` (the freshness check)
reads the same layout.

Exit status: 0 stored (one JSON line on stdout); 1 refused or failed (reason on stderr).
"""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import signal
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("TAUCETI_FORGEJO_BACKUP_ROOT") or "~/.local/share/tauceti-forgejo-backup").expanduser()
NAME_RE = re.compile(r"^forgejo-(\d{8}T\d{6}Z)\.tar\.zst\.age$")
MAX_SIZE = 16 * 1024**3
# A backup's name carries urd's clock: accept it up to a day old (a retry) and 10 minutes ahead.
MAX_AGE_SECONDS = 86400
MAX_SKEW_SECONDS = 600
DEADLINE_SECONDS = 2 * 3600
KEEP_DAILY = 14
KEEP_WEEKLY = 8
CHUNK = 1024 * 1024
AGE_MAGIC = b"age-encryption.org/v1\n"
_B64 = re.compile(rb"^[A-Za-z0-9+/]*$")


def backup_time(name: str) -> dt.datetime | None:
    """When the backup NAME was taken (UTC), or None when NAME is not a backup's name."""
    match = NAME_RE.match(name)
    if not match:
        return None
    try:
        return dt.datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.UTC)
    except ValueError:
        return None


def check_age_header(head: bytes, total_size: int) -> str | None:
    """None when `head` (the first bytes of a file of `total_size` bytes) starts a well-formed age v1
    file with an X25519 recipient and room for a payload; otherwise what is wrong. Only the structure
    is checked: decrypting needs the private key, which lives on neither urd nor tauchonki2."""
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


def keep_set(names: list[str], daily: int = KEEP_DAILY, weekly: int = KEEP_WEEKLY) -> set[str]:
    """The backups to keep: the newest of each of the `daily` most recent days and of the `weekly`
    most recent ISO weeks (UTC), and the newest overall."""
    dated = sorted(((t, n) for n in names if (t := backup_time(n)) is not None), reverse=True)
    keep: set[str] = set()
    if dated:
        keep.add(dated[0][1])
    for period, limit in ((lambda t: t.date(), daily), (lambda t: t.isocalendar()[:2], weekly)):
        seen: list = []
        for t, name in dated:
            key = period(t)
            if key in seen:
                continue
            if len(seen) >= limit:
                break
            seen.append(key)
            keep.add(name)
    return keep


def prune(archive: Path, stored: str) -> list[str]:
    """Remove the backups `keep_set` does not keep (never `stored`) and stale partial uploads."""
    names = [p.name for p in archive.iterdir() if backup_time(p.name) is not None]
    keep = keep_set(names) | {stored}
    removed = []
    for name in sorted(set(names) - keep):
        (archive / name).unlink()
        removed.append(name)
    for partial in archive.glob(".*.partial"):  # left by a receiver that was killed
        if partial.stat().st_mtime < time.time() - 86400:
            partial.unlink()
    return removed


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(CHUNK):
            digest.update(block)
    return digest.hexdigest()


def fail(message: str) -> int:
    print(f"forgejo-backup receive: {message}", file=sys.stderr)
    return 1


def parse(command: str, now: float | None = None) -> tuple[str, int, str]:
    parts = command.split()
    if len(parts) != 4 or parts[0] != "store":
        raise ValueError("the only command is: store NAME SIZE SHA256")
    _, name, size, digest = parts
    taken = backup_time(name)
    if taken is None:
        raise ValueError(f"refusing name {name!r}")
    # Retention and the freshness check go by the name's time, so it must be about now: a
    # future-dated name would outrank every real backup and could prune them all.
    now = time.time() if now is None else now
    if not now - MAX_AGE_SECONDS <= taken.timestamp() <= now + MAX_SKEW_SECONDS:
        raise ValueError(f"refusing {name}: its time is not within the last day (receiver clock {now:.0f})")
    if not size.isdigit() or not 0 < int(size) <= MAX_SIZE:
        raise ValueError(f"refusing size {size!r}")
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("refusing SHA-256")
    return name, int(size), digest


def _read_exactly(stdin, size: int, sink) -> tuple[str, bytes]:
    """Read exactly `size` bytes from `stdin` into `sink`; returns their SHA-256 and first 64 KiB."""
    hasher = hashlib.sha256()
    received = 0
    head = b""
    while block := stdin.read(CHUNK):
        received += len(block)
        if received > size:
            raise ValueError(f"more than the announced {size} bytes")
        if len(head) < 65536:
            head += block[: 65536 - len(head)]
        hasher.update(block)
        sink(block)
    if received != size:
        raise ValueError(f"received {received} bytes, announced {size}")
    return hasher.hexdigest(), head


def store(stdin, name: str, size: int, digest: str, root: Path = ROOT) -> dict:
    """Receive into a private partial file, check it, then (under the lock, briefly) rename it into
    place and prune. A slow or stuck upload never holds the lock."""
    archive = root / "archive"
    archive.mkdir(parents=True, exist_ok=True, mode=0o700)
    final = archive / name
    if final.exists():
        # A retry whose first answer was lost: the content must be the same.
        sent, _ = _read_exactly(stdin, size, lambda block: None)
        if sent != digest or final.stat().st_size != size or sha256_file(final) != digest:
            raise ValueError(f"{name} already exists with other content")
        with _locked(root):
            return {"stored": name, "size": size, "sha256": digest, "existing": True, "pruned": prune(archive, name)}
    partial = archive / f".{name}.{os.getpid()}.partial"
    try:
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as out:
            sent, head = _read_exactly(stdin, size, out.write)
            out.flush()
            os.fsync(out.fileno())
        if sent != digest:
            raise ValueError("SHA-256 does not match")
        if problem := check_age_header(head, size):
            raise ValueError(problem)
        with _locked(root):
            if final.exists():
                raise ValueError(f"{name} appeared during the upload")
            os.rename(partial, final)
            dirfd = os.open(archive, os.O_RDONLY)
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
            return {"stored": name, "size": size, "sha256": digest, "existing": False, "pruned": prune(archive, name)}
    finally:
        partial.unlink(missing_ok=True)


class _locked:
    def __init__(self, root: Path):
        self.path = root / ".lock"

    def __enter__(self):
        self.handle = self.path.open("a")
        fcntl.flock(self.handle, fcntl.LOCK_EX)

    def __exit__(self, *exc):
        self.handle.close()


def _deadline(signum, frame):
    raise TimeoutError(f"upload not finished within {DEADLINE_SECONDS} s")


def main() -> int:
    try:
        name, size, digest = parse(os.environ.get("SSH_ORIGINAL_COMMAND", ""))
        signal.signal(signal.SIGALRM, _deadline)
        signal.alarm(DEADLINE_SECONDS)
        result = store(sys.stdin.buffer, name, size, digest)
        signal.alarm(0)
    except (ValueError, OSError) as error:
        return fail(str(error))
    print(json.dumps(result, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
