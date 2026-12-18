#!/usr/bin/env bash
# Install or update the nightly Forgejo backup on urd (services/forgejo-backup/README.md).
#
# Run as an account with sudo (kim), from any copy of this repository. Installs exactly what
# origin/main of TauCetiWorker contains, whatever copy of this script is run: it fetches the shared
# clone at $TAUCETI_FORGEJO_BACKUP_CHECKOUT (default ~/TauCetiForgejoBackup, cloned when absent; its
# working tree is never touched) and copies from origin/main:
#
#   forgejo-backup.sh             -> /usr/local/lib/tauceti-forgejo-backup/ (root, 0755)
#   tauceti-forgejo-backup.{service,timer} -> /etc/systemd/system/ (root, 0644)
#   age-recipients.txt, receiver-known-hosts -> /etc/tauceti-forgejo-backup/ (root:git, 0644)
#
# It installs the apt packages age, sqlite3 and zstd when missing, and creates the push key
# /etc/tauceti-forgejo-backup/id_ed25519 (git, 0600) when absent; it prints the key's
# authorized_keys line for tauchonki2. It then enables the timer. Nothing else on the host changes,
# and Forgejo is not touched. Rerunning it is an update.
#
# Usage: services/forgejo-backup/install.sh [--no-start]
#
#   --no-start   install files and units but do not enable the timer.
#
# Exit status: 0 on success; 1 on a setup failure.
set -euo pipefail

REPO_URL="https://github.com/TauCetiProject/TauCetiWorker.git"
CHECKOUT="${TAUCETI_FORGEJO_BACKUP_CHECKOUT:-$HOME/TauCetiForgejoBackup}"
LIB=/usr/local/lib/tauceti-forgejo-backup
CONFIG=/etc/tauceti-forgejo-backup
UNIT_DIR=/etc/systemd/system
UNITS=(tauceti-forgejo-backup.service tauceti-forgejo-backup.timer)
PACKAGES=(age sqlite3 zstd)
START=1

while [ $# -gt 0 ]; do
  case "$1" in
    --no-start) START=0; shift ;;
    -h|--help) sed -n '2,23p' "$0"; exit 0 ;;
    *) echo "install.sh: unknown argument $1" >&2; exit 1 ;;
  esac
done

log() { echo "forgejo-backup install.sh: $*" >&2; }
die() { log "$*"; exit 1; }

id git >/dev/null 2>&1 || die "the Forgejo user git does not exist on this host"
for unit in "${UNITS[@]}"; do
  for dropin in "$UNIT_DIR/$unit.d"/*.conf; do
    if [ -e "$dropin" ]; then
      die "systemd drop-in $dropin overrides the installed unit; remove it, then rerun"
    fi
  done
done

missing=()
for package in "${PACKAGES[@]}"; do
  dpkg-query -W -f='${Status}' "$package" 2>/dev/null | grep -q "install ok installed" || missing+=("$package")
done
if [ "${#missing[@]}" -gt 0 ]; then
  log "installing apt packages: ${missing[*]}"
  sudo apt-get install -y --no-install-recommends "${missing[@]}"
fi

if [ ! -d "$CHECKOUT/.git" ] && [ ! -f "$CHECKOUT/HEAD" ]; then
  log "cloning $REPO_URL into $CHECKOUT"
  git clone --quiet --no-checkout --filter=blob:none "$REPO_URL" "$CHECKOUT"
fi
git -C "$CHECKOUT" fetch --quiet origin main
revision="$(git -C "$CHECKOUT" rev-parse --verify 'refs/remotes/origin/main^{commit}')"

sudo install -d -m 0755 -o root -g root "$LIB"
sudo install -d -m 0750 -o root -g git "$CONFIG"
staging="$(mktemp -d)"
trap 'rm -rf "$staging"' EXIT
install_from_main() { # path-in-repo destination mode group
  git -C "$CHECKOUT" show "$revision:services/forgejo-backup/$1" >"$staging/$1"
  sudo install -m "$3" -o root -g "$4" "$staging/$1" "$2.new"
  sudo mv -f "$2.new" "$2"
}
install_from_main forgejo-backup.sh "$LIB/forgejo-backup.sh" 0755 root
install_from_main age-recipients.txt "$CONFIG/age-recipients.txt" 0644 git
install_from_main receiver-known-hosts "$CONFIG/known_hosts" 0644 git
for unit in "${UNITS[@]}"; do
  install_from_main "$unit" "$UNIT_DIR/$unit" 0644 root
done
echo "$revision" | sudo tee "$LIB/REVISION" >/dev/null
log "installed TauCetiWorker $revision"

if ! sudo test -f "$CONFIG/id_ed25519"; then
  log "creating the push key $CONFIG/id_ed25519"
  sudo ssh-keygen -q -t ed25519 -N '' -C "tauceti-forgejo-backup@$(hostname)" -f "$CONFIG/id_ed25519"
fi
sudo chown git:git "$CONFIG/id_ed25519"
sudo chmod 0600 "$CONFIG/id_ed25519"
sudo chmod 0644 "$CONFIG/id_ed25519.pub"
addresses="$(hostname -I 2>/dev/null | tr ' ' '\n' | grep -v -e '^$' -e '^fe80' -e '^10\.' -e '^172\.' -e '^192\.168\.' | paste -sd, - || true)"
log "the receiver's ~/.ssh/authorized_keys needs this line (README.md, \"Install\"):"
echo "restrict,from=\"${addresses:-ADDRESSES}\",command=\"/usr/bin/env python3 -I /home/kim/.local/share/tauceti-forgejo-backup/bin/receive.py\" $(sudo cat "$CONFIG/id_ed25519.pub")"

if command -v systemd-analyze >/dev/null; then
  sudo systemd-analyze verify "${UNITS[@]/#/$UNIT_DIR/}"
fi
sudo systemctl daemon-reload
if [ "$START" = 1 ]; then
  sudo systemctl enable --now tauceti-forgejo-backup.timer
  systemctl list-timers --no-pager tauceti-forgejo-backup.timer
  log "run one backup now with: sudo systemctl start tauceti-forgejo-backup.service"
fi
