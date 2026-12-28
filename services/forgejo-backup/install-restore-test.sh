#!/usr/bin/env bash
# Install or update the weekly Forgejo backup restore test on chungus2 (services/forgejo-backup/README.md).
#
# Installs exactly what origin/main of TauCetiWorker contains, whatever copy of this script is run:
# it fetches the shared clone at $TAUCETI_FORGEJO_BACKUP_CHECKOUT (default ~/TauCetiForgejoBackup,
# cloned when absent; its working tree is never touched), copies restore_test.py to
# ~/.local/share/tauceti-forgejo-backup/bin/ and the two user units from origin/main, reloads systemd
# and enables the timer. It needs the age private key at ~/.config/tauceti-forgejo/backup-age-key.txt
# (mode 600), `age` and `zstd` on the unit's PATH, and SSH access to tauchonki2. Rerunning it is an
# update.
#
# Usage: services/forgejo-backup/install-restore-test.sh [--no-start]
#
#   --no-start   install files and units but do not enable the timer.
#
# Exit status: 0 on success; 1 on a setup failure.
set -euo pipefail

REPO_URL="https://github.com/TauCetiProject/TauCetiWorker.git"
CHECKOUT="${TAUCETI_FORGEJO_BACKUP_CHECKOUT:-$HOME/TauCetiForgejoBackup}"
DATA="$HOME/.local/share/tauceti-forgejo-backup"
KEY="$HOME/.config/tauceti-forgejo/backup-age-key.txt"
UNIT_DIR="$HOME/.config/systemd/user"
UNITS=(tauceti-forgejo-restore-test.service tauceti-forgejo-restore-test.timer)
START=1

while [ $# -gt 0 ]; do
  case "$1" in
    --no-start) START=0; shift ;;
    -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
    *) echo "install-restore-test.sh: unknown argument $1" >&2; exit 1 ;;
  esac
done

log() { echo "forgejo-backup install-restore-test.sh: $*" >&2; }
die() { log "$*"; exit 1; }

for unit in "${UNITS[@]}"; do
  for dropin in "$UNIT_DIR/$unit.d"/*.conf; do
    if [ -e "$dropin" ]; then
      die "systemd drop-in $dropin overrides the installed unit; remove it, then rerun"
    fi
  done
done
[ -f "$KEY" ] || die "$KEY is missing (README.md, \"Keys\")"
[ "$(stat -c %a "$KEY")" = 600 ] || die "$KEY must be mode 600"
UNIT_PATH="$HOME/.nix-profile/bin:/etc/profiles/per-user/$USER/bin:/run/current-system/sw/bin:/usr/local/bin:/usr/bin:/bin"
for tool in age zstd tar ssh python3; do
  PATH="$UNIT_PATH" command -v "$tool" >/dev/null || die "$tool is not on the unit's PATH ($UNIT_PATH)"
done

mkdir -p "$DATA/bin" "$UNIT_DIR"
chmod 0700 "$DATA"
if [ ! -d "$CHECKOUT/.git" ] && [ ! -f "$CHECKOUT/HEAD" ]; then
  log "cloning $REPO_URL into $CHECKOUT"
  git clone --quiet --no-checkout --filter=blob:none "$REPO_URL" "$CHECKOUT"
fi
git -C "$CHECKOUT" fetch --quiet origin main
revision="$(git -C "$CHECKOUT" rev-parse --verify 'refs/remotes/origin/main^{commit}')"

install_from_main() { # path-in-repo destination mode
  local tmp
  tmp="$(mktemp "$2.XXXXXX")"
  git -C "$CHECKOUT" show "$revision:$1" >"$tmp"
  chmod "$3" "$tmp"
  mv -f "$tmp" "$2"
}
install_from_main services/forgejo-backup/restore_test.py "$DATA/bin/restore_test.py" 0755
for unit in "${UNITS[@]}"; do
  install_from_main "services/forgejo-backup/$unit" "$UNIT_DIR/$unit" 0644
done
echo "$revision" >"$DATA/REVISION"
log "installed TauCetiWorker $revision"

if command -v systemd-analyze >/dev/null; then
  systemd-analyze --user verify "${UNITS[@]/#/$UNIT_DIR/}"
fi
systemctl --user daemon-reload
if [ "$START" = 1 ]; then
  systemctl --user enable --now tauceti-forgejo-restore-test.timer
  systemctl --user list-timers --no-pager tauceti-forgejo-restore-test.timer
  log "run the test now with: systemctl --user start tauceti-forgejo-restore-test.service"
fi
