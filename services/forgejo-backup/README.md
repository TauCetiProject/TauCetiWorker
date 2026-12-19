# Nightly encrypted backup of the Forgejo database

Forgejo on urd keeps everything except git data in one SQLite database: PRs, reviews, comments,
users, teams and tokens (decision 427). Git refs already have an off-host copy
([forgejo-mirror](../forgejo-mirror/README.md), every 5 minutes), so this backup covers the
database, `/etc/forgejo` (app.ini and the secret files) and `/var/lib/forgejo/custom`, not the
repositories.

| where | what | installed by |
| --- | --- | --- |
| urd | `tauceti-forgejo-backup.timer` (nightly, 16:40 UTC) runs `forgejo-backup.sh` as `git` | `install.sh` |
| tauchonki2 | `~/.local/share/tauceti-forgejo-backup/archive/`, written only by urd's push key through `receive.py` | `services/queue/install-monitoring.sh` (plus one `authorized_keys` line, below) |
| tauchonki2 | `tauceti-queue-forgejo-backup-check.timer` (hourly), `tauceti_queue/forgejo_backup.py` | `services/queue/install-monitoring.sh` |
| chungus2 | `tauceti-forgejo-restore-test.timer` (weekly, Sunday 20:00 UTC), `restore_test.py` | `install-restore-test.sh` |

## What a backup is

`forgejo-backup.sh` takes an online copy with the sqlite3 shell's `.backup` (consistent while
Forgejo runs; about 5 s for the 2.8 GB database in December 2026), switches the copy to a rollback
journal, and refuses to ship it unless `PRAGMA integrity_check` says `ok`. It then tars the copy, a
`MANIFEST` (time, database size, row counts of repository, pull_request and user),
`etc/forgejo` and `var/lib/forgejo/custom`, compresses the tar with zstd and encrypts it with
[age](https://age-encryption.org) to the public key in `age-recipients.txt`. The result,
`forgejo-YYYYMMDDTHHMMSSZ.tar.zst.age`, is about 330 MB.

It pushes the file over SSH with its own key, `/etc/tauceti-forgejo-backup/id_ed25519` (owner
`git`, mode 600). On tauchonki2 that key's `authorized_keys` entry is `restrict`ed, accepted only
from urd's addresses, and forced to run `receive.py`, which accepts one command,
`store NAME SIZE SHA256`, with NAME's time within the last day by tauchonki2's clock (so a
future-dated name cannot outrank and prune the real copies). It writes the file under `archive/` only, checks its size, SHA-256 and age
header before renaming it into place, and answers with JSON that the sender checks. A failed push
is retried twice. After each store the receiver keeps the newest copy of each of the 14 most recent
days and of the 8 most recent ISO weeks, and deletes the rest.

## Keys

- **age private key**: chungus2 `~/.config/tauceti-forgejo/backup-age-key.txt` (mode 600) and a
  copy in Kim's password manager. It is on neither urd nor tauchonki2, so neither host can read a
  backup. The public key is `age-recipients.txt` in this directory; to rotate, generate a new pair
  with `age-keygen -o <file>` on chungus2, replace the public key here, merge, and rerun
  `install.sh` on urd. Older backups still need the old private key.
- **push key**: urd `/etc/tauceti-forgejo-backup/id_ed25519`, created by `install.sh`. It can
  only store new backups on tauchonki2.
- **receiver host key**: `receiver-known-hosts` here, installed as
  `/etc/tauceti-forgejo-backup/known_hosts`; the push refuses any other host key.

## Install

On urd, as kim (uses sudo), from any copy of this repository:

```sh
services/forgejo-backup/install.sh
```

It copies the script, units, public key and known host from TauCetiWorker `origin/main` (fetched
into `~/TauCetiForgejoBackup`, cloned when absent), installs the apt packages `age`, `sqlite3` and
`zstd` when missing, creates the push key when absent, enables the timer and prints the push key's
`authorized_keys` line. It changes nothing else on the host and does not touch Forgejo.

On tauchonki2, the receiver and the freshness check come with the queue's monitoring units
(`~/TauCetiQueue/services/queue/install-monitoring.sh`, no arguments; docs/queue/operations.md,
"Install and update"). Once, add the line `install.sh` printed to kim's `~/.ssh/authorized_keys`:

```
restrict,from="54.39.100.138,2607:5300:203:378a::",command="/usr/bin/env python3 -I /home/kim/.local/share/tauceti-forgejo-backup/bin/receive.py" ssh-ed25519 AAAA... tauceti-forgejo-backup@urd
```

On chungus2 (needs `age` and `zstd`, here from `nix profile install nixpkgs#age`, and the private key):

```sh
services/forgejo-backup/install-restore-test.sh
```

Rerun each installer after a change to its files lands on main.

## Alerts and status

The hourly check on tauchonki2 runs on the receiving side, so it fires whatever stops the backups
on urd. It finds a problem when there is no backup or the newest is over 36 h old, when the
newest's age header is malformed, when the newest is under half the previous one's size (or under
1 MiB), and when the weekly restore test failed or its result is missing or over 8 days old. It
sends one Zulip direct message to the operator per incident, through the queue's progress-alert
configuration (`TAUCETI_QUEUE_PROGRESS_ALERT_ZULIP_CONFIG` in
`~/.config/tauceti-queue/monitoring-environment`, the same bot as the queue's other alerts), a
reminder every 24 h while it lasts or when a new kind of problem joins it, and a recovery message
when it clears. Messages are saved before they are sent; one that is not delivered (Zulip down, the
configuration missing) is retried on the next run. While a problem lasts the unit shows failed.

Each run writes `~/.local/share/tauceti-forgejo-backup/status.json` on tauchonki2 (newest backup,
age, size, copies, restore test, problems). To see what a run would send, with any threshold,
without sending or writing anything:

```sh
cd "$(systemctl --user show -p WorkingDirectory --value tauceti-queue-forgejo-backup-check.service)"
.venv/bin/python -m tauceti_queue.forgejo_backup check --dry-run --max-age-hours 1
```

## Operate

```sh
# urd
systemctl list-timers tauceti-forgejo-backup.timer
sudo systemctl start tauceti-forgejo-backup.service      # one backup now
journalctl -u tauceti-forgejo-backup.service --since -2d
# tauchonki2
ls -l ~/.local/share/tauceti-forgejo-backup/archive
cat ~/.local/share/tauceti-forgejo-backup/status.json
journalctl --user -u tauceti-queue-forgejo-backup-check --since -1d
# chungus2
systemctl --user start tauceti-forgejo-restore-test.service
journalctl --user -u tauceti-forgejo-restore-test --since -1d
```

## Restore

On chungus2 (or wherever the private key is), into a private directory:

```sh
umask 077; mkdir restore && cd restore
scp tauchonki2:.local/share/tauceti-forgejo-backup/archive/forgejo-<time>.tar.zst.age .
age --decrypt --identity ~/.config/tauceti-forgejo/backup-age-key.txt forgejo-<time>.tar.zst.age \
  | zstd -d | tar -x
cat MANIFEST
sqlite3 forgejo.db 'PRAGMA integrity_check'
```

The tree holds `forgejo.db`, `MANIFEST`, `etc/forgejo/` (app.ini, secret_key, internal_token,
oauth2_jwt_secret) and `var/lib/forgejo/custom/`. To put it back on a Forgejo host, follow
[forgejo-move-to-urd.md](../../docs/forgejo-move-to-urd.md) section 2 with these files in place of
the dump's: with Forgejo stopped, `forgejo.db` to `/var/lib/forgejo/data/forgejo.db` (owner `git`,
mode 640; remove any stale `forgejo.db-wal` and `forgejo.db-shm` first), `etc/forgejo/*` to
`/etc/forgejo` (root:git 0640), `custom/` to `/var/lib/forgejo/custom`. The repositories come from
the host's disk or the [mirror](../forgejo-mirror/README.md) (`forgejo_restore.py`). The secret files
must be these: new ones would not decrypt what the database stores. Remove the decrypted copy
afterwards; it holds token hashes and the secret key.
