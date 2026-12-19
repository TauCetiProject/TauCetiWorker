#!/usr/bin/env python3
"""Restore-test the newest Forgejo backup on chungus2, where the age private key is
(services/forgejo-backup/README.md, "Restore test").

It fetches the newest backup from the receiver (`--host`, default tauchonki2) over SSH, decrypts it
with `age` and the key `--identity`, unpacks it into a private scratch directory and checks:

- `PRAGMA integrity_check` on the database is `ok`;
- the tables repository, pull_request and user have rows, as many as the MANIFEST urd wrote;
- `etc/forgejo` holds a non-empty app.ini, secret_key, internal_token and oauth2_jwt_secret.

Nothing from the backup is printed. A SIGTERM (systemd's timeout) fails the test, removes the
scratch directory and still reports. The result (time, archive, ok, counts or the failure) is written
to the receiver as `restore-test.json`, where the hourly freshness check
(`tauceti_queue/forgejo_backup.py`) alerts a human when it failed or is over 8 days old. The scratch
directory is removed in every case.

Exit status: 0 the test passed; 1 it failed (or the result could not be reported).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

NAME_RE = re.compile(r"^forgejo-\d{8}T\d{6}Z\.tar\.zst\.age$")
TABLES = ("repository", "pull_request", "user")
SECRETS = ("app.ini", "secret_key", "internal_token", "oauth2_jwt_secret")


class Failed(Exception):
    pass


def ssh(host: str, command: str, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=30", host, command], **kwargs)


def newest(host: str, remote: str) -> str:
    listing = ssh(host, f"ls -1 {shlex.quote(remote)}/archive", capture_output=True, text=True, timeout=120)
    if listing.returncode != 0:
        raise Failed(f"cannot list {host}:{remote}/archive: {listing.stderr.strip()[:300]}")
    names = sorted(n for n in listing.stdout.split() if NAME_RE.match(n))
    if not names:
        raise Failed(f"no backups in {host}:{remote}/archive")
    return names[-1]


def fetch(host: str, remote: str, name: str, dest: Path) -> None:
    with dest.open("wb") as out:
        result = ssh(
            host, f"cat {shlex.quote(remote)}/archive/{name}", stdout=out, stderr=subprocess.PIPE, timeout=3600
        )
    if result.returncode != 0:
        raise Failed(f"cannot fetch {name}: {result.stderr.decode(errors='replace').strip()[:300]}")


def unpack(archive: Path, identity: Path, dest: Path) -> None:
    dest.mkdir(mode=0o700)
    age = subprocess.Popen(
        ["age", "--decrypt", "--identity", str(identity), str(archive)], stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    zstd = subprocess.Popen(
        ["zstd", "-q", "-d", "-c"], stdin=age.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    age.stdout.close()
    tar = subprocess.Popen(
        ["tar", "--extract", "--file", "-", "--directory", str(dest), "--no-same-owner"],
        stdin=zstd.stdout,
        stderr=subprocess.PIPE,
    )
    zstd.stdout.close()
    try:
        tar_err = tar.communicate()[1]
        zstd_err = zstd.communicate()[1]
        age_err = age.communicate()[1]
    finally:  # a SIGTERM (Failed) mid-way: stop the pipeline before the scratch directory goes
        for process in (age, zstd, tar):
            if process.poll() is None:
                process.kill()
                process.wait()
    for step, process, err in (("age", age, age_err), ("zstd", zstd, zstd_err), ("tar", tar, tar_err)):
        if process.returncode != 0:
            raise Failed(f"{step} failed: {err.decode(errors='replace').strip()[:300]}")


def regular(root: Path, relative: str) -> Path:
    """`root/relative` when the archive holds it as a non-empty regular file (not a symlink)."""
    path = root / relative
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise Failed(f"the backup holds no {relative}") from None
    if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
        raise Failed(f"{relative} in the backup is not a non-empty regular file")
    return path


def manifest(root: Path) -> dict[str, str]:
    text = regular(root, "MANIFEST").read_text()
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def verify(root: Path) -> dict:
    database = regular(root, "forgejo.db")
    expected = manifest(root)
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        rows = [r[0] for r in connection.execute("PRAGMA integrity_check")]
        if rows != ["ok"]:
            raise Failed(f"integrity_check: {'; '.join(map(str, rows[:5]))}")
        counts = {t: connection.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in TABLES}
    except sqlite3.Error as error:
        raise Failed(f"sqlite: {error}") from error
    finally:
        connection.close()
    for table, count in counts.items():
        if count <= 0:
            raise Failed(f"table {table} is empty")
    for table, count in counts.items():
        recorded = expected.get(f"count_{table}")
        if recorded is None:
            raise Failed(f"the MANIFEST has no count_{table}")
        if recorded.strip() != str(count):
            raise Failed(f"table {table} has {count} rows, the MANIFEST says {recorded.strip()}")
    for name in SECRETS:
        regular(root, f"etc/forgejo/{name}")
    custom = root / "var/lib/forgejo/custom"
    if custom.is_symlink() or not custom.is_dir():
        raise Failed("var/lib/forgejo/custom is missing")
    return {"counts": counts, "database_bytes": database.stat().st_size, "created": expected.get("created")}


def report(host: str, remote: str, result: dict) -> None:
    target = f"{shlex.quote(remote)}/restore-test.json"
    command = f"umask 077 && cat > {target}.tmp && mv -f {target}.tmp {target}"
    sent = ssh(
        host, command, input=json.dumps(result, sort_keys=True) + "\n", text=True, capture_output=True, timeout=120
    )
    if sent.returncode != 0:
        raise Failed(f"cannot write the result to {host}: {sent.stderr.strip()[:300]}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--host", default="tauchonki2")
    parser.add_argument("--remote-dir", default=".local/share/tauceti-forgejo-backup")
    parser.add_argument(
        "--identity", type=Path, default=Path("~/.config/tauceti-forgejo/backup-age-key.txt").expanduser()
    )
    parser.add_argument("--scratch", type=Path, default=Path("~/.local/state/tauceti-forgejo-backup").expanduser())
    parser.add_argument("--archive", help="test this backup instead of the newest")
    parser.add_argument("--no-report", action="store_true", help="do not write the result to the receiver")
    args = parser.parse_args(argv)

    def terminated(signum, frame):
        raise Failed(f"stopped by signal {signum} (TimeoutStartSec?)")

    signal.signal(signal.SIGTERM, terminated)
    started = dt.datetime.now(dt.UTC)
    result: dict = {"tested_at": started.isoformat(timespec="seconds"), "host": os.uname().nodename, "ok": False}
    status = 1
    args.scratch.mkdir(parents=True, exist_ok=True, mode=0o700)
    work = Path(tempfile.mkdtemp(prefix="restore-test.", dir=args.scratch))
    try:
        if not args.identity.is_file():
            raise Failed(f"the age identity {args.identity} is missing")
        if args.identity.stat().st_mode & 0o077:
            raise Failed(f"the age identity {args.identity} must be mode 600")
        name = args.archive or newest(args.host, args.remote_dir)
        if not NAME_RE.match(name):
            raise Failed(f"refusing archive name {name!r}")
        result["archive"] = name
        fetch(args.host, args.remote_dir, name, work / name)
        result["archive_bytes"] = (work / name).stat().st_size
        unpack(work / name, args.identity, work / "restore")
        (work / name).unlink()
        result.update(verify(work / "restore"))
        result["ok"] = True
        status = 0
    except (Failed, OSError, subprocess.SubprocessError) as error:
        result["error"] = str(error)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    result["seconds"] = round((dt.datetime.now(dt.UTC) - started).total_seconds())
    print(f"forgejo restore test: {json.dumps(result, sort_keys=True)}", flush=True)
    if not args.no_report:
        try:
            report(args.host, args.remote_dir, result)
        except (Failed, OSError, subprocess.SubprocessError) as error:
            print(f"forgejo restore test: {error}", file=sys.stderr)
            return 1
    return status


if __name__ == "__main__":
    sys.exit(main())
