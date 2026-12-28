#!/usr/bin/env bash
# Nightly encrypted backup of Forgejo's database, configuration and secrets, pushed to tauchonki2
# (services/forgejo-backup/README.md). Run by tauceti-forgejo-backup.service on urd as user git.
#
# 1. An online copy of the SQLite database with the sqlite3 shell's `.backup`, which is consistent
#    while Forgejo keeps running; switched to a rollback journal so the copy is one file.
# 2. `PRAGMA integrity_check` on the copy; anything but `ok` stops the run before anything ships.
# 3. A tar of the copy, a MANIFEST (time, sizes, row counts), /etc/forgejo and
#    /var/lib/forgejo/custom, compressed with zstd and encrypted with age to the recipients in
#    $CONFIG/age-recipients.txt. The private key is on neither urd nor tauchonki2.
# 4. A push over SSH with the dedicated key $CONFIG/id_ed25519, whose forced command on the
#    receiver (receive.py) stores the file after checking its size, SHA-256 and age header.
#
# Exit status: 0 shipped; 1 failed (nothing, or nothing new, on the receiver).
set -euo pipefail
umask 077

DB="${TAUCETI_FORGEJO_BACKUP_DB:-/var/lib/forgejo/data/forgejo.db}"
CONFIG="${TAUCETI_FORGEJO_BACKUP_CONFIG:-/etc/tauceti-forgejo-backup}"
DEST="${TAUCETI_FORGEJO_BACKUP_DEST:?TAUCETI_FORGEJO_BACKUP_DEST (user@host) is required}"
# Paths archived beside the database, relative to /.
read -r -a EXTRA <<<"${TAUCETI_FORGEJO_BACKUP_PATHS:-etc/forgejo var/lib/forgejo/custom}"
SOURCE_ROOT="${TAUCETI_FORGEJO_BACKUP_SOURCE_ROOT:-/}"
PUSH_ATTEMPTS="${TAUCETI_FORGEJO_BACKUP_PUSH_ATTEMPTS:-3}"
PUSH_RETRY_SECONDS="${TAUCETI_FORGEJO_BACKUP_PUSH_RETRY_SECONDS:-120}"

log() { echo "forgejo-backup: $*" >&2; }
die() { log "$*"; exit 1; }

for tool in sqlite3 zstd age tar ssh sha256sum; do
  command -v "$tool" >/dev/null || die "$tool is required"
done
[ -r "$DB" ] || die "cannot read $DB"
[ -s "$CONFIG/age-recipients.txt" ] || die "$CONFIG/age-recipients.txt is missing"

work="$(mktemp -d "${TMPDIR:-/var/tmp}/tauceti-forgejo-backup.XXXXXX")"
trap 'rm -rf "$work"' EXIT
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
name="forgejo-$stamp.tar.zst.age"

# --- 1. online copy -------------------------------------------------------------------------------
# `.backup` restarts when another connection writes during the copy; a few seconds' copy rarely
# restarts, but a busy minute could keep it going, so each attempt is bounded and retried.
copied=0
for attempt in 1 2 3; do
  rm -f "$work/forgejo.db"
  if timeout 900 sqlite3 -bail -cmd ".timeout 30000" "$DB" ".backup '$work/forgejo.db'"; then
    copied=1
    break
  fi
  log "online copy attempt $attempt failed; retrying"
  sleep 30
done
[ "$copied" = 1 ] || die "could not copy $DB"
mode="$(sqlite3 -bail "$work/forgejo.db" "PRAGMA journal_mode=DELETE;")"
[ "$mode" = delete ] || die "could not switch the copy to a rollback journal (got: $mode)"

# --- 2. integrity -----------------------------------------------------------------------------------
integrity="$(sqlite3 -bail "$work/forgejo.db" "PRAGMA integrity_check;" 2>&1 | head -n 20 || true)"
[ "$integrity" = ok ] || die "integrity_check failed on the copy, not shipping it: $integrity"
counts="$(sqlite3 -bail "$work/forgejo.db" \
  "SELECT 'repository=' || (SELECT count(*) FROM repository) || ' pull_request=' || (SELECT count(*) FROM pull_request) || ' user=' || (SELECT count(*) FROM user);")"
db_bytes="$(stat -c %s "$work/forgejo.db")"
{
  echo "created=$stamp"
  echo "host=$(hostname)"
  echo "database=$DB"
  echo "database_bytes=$db_bytes"
  echo "integrity_check=ok"
  for pair in $counts; do echo "count_$pair"; done
  echo "paths=${EXTRA[*]}"
} >"$work/MANIFEST"

# --- 3. archive, compress, encrypt --------------------------------------------------------------------
tar --create --file - --directory "$work" forgejo.db MANIFEST --directory "$SOURCE_ROOT" "${EXTRA[@]}" \
  | zstd -q -T0 -10 \
  | age --encrypt --recipients-file "$CONFIG/age-recipients.txt" --output "$work/$name"
rm -f "$work/forgejo.db"
size="$(stat -c %s "$work/$name")"
digest="$(sha256sum "$work/$name" | cut -d' ' -f1)"
[ "$size" -gt 0 ] || die "the encrypted archive is empty"

# --- 4. push --------------------------------------------------------------------------------------
ssh_opts=(-F /dev/null -i "$CONFIG/id_ed25519" -o IdentitiesOnly=yes -o BatchMode=yes
          -o "UserKnownHostsFile=$CONFIG/known_hosts" -o GlobalKnownHostsFile=none -o StrictHostKeyChecking=yes
          -o ConnectTimeout=30 -o ServerAliveInterval=30 -o ServerAliveCountMax=4)
for attempt in $(seq 1 "$PUSH_ATTEMPTS"); do
  if answer="$(ssh "${ssh_opts[@]}" "$DEST" "store $name $size $digest" <"$work/$name")" \
     && [[ "$answer" == *"\"stored\": \"$name\""* ]] && [[ "$answer" == *"\"sha256\": \"$digest\""* ]]; then
    log "shipped $name: $size bytes encrypted, database $db_bytes bytes, integrity ok, $counts; receiver: $answer"
    exit 0
  fi
  log "push attempt $attempt of $PUSH_ATTEMPTS to $DEST failed${answer:+ (answer: $answer)}"
  [ "$attempt" -lt "$PUSH_ATTEMPTS" ] && sleep "$PUSH_RETRY_SECONDS"
done
die "could not push $name to $DEST"
