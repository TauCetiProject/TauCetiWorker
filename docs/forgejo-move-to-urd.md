# Moving Forgejo to urd

Decision 392 (option B, 16 Dec 2026) moves git.taucetiproject.org from the 8 vCPU host
`tauceti-git` (158.69.179.211, NixOS, root: Joscha and Sebastian) to urd (54.39.100.138, Ubuntu
26.04, 96 threads, 125 GiB, owned by David Roe, `kim` has sudo). It goes in two rounds: a rehearsal
dump restored on urd that nobody writes to, checked against the live site, then a final dump under a
write freeze and a DNS switch. Production configuration rows F19 and F20 in
[production-config.md](production-config.md) record what is installed on urd.

Who does what:

- **Joscha or Sebastian** (root on `tauceti-git`): both dumps, stopping the old Forgejo at
  cutover, and later retiring it in `leanprover/fro-infra`.
- **David** (urd's owner): opens TCP 80 and 443 in urd's ufw at cutover. SSH (22) is already open.
  `/scratch` and the `norn` account are his workers' and are not touched.
- **Kim** (Cloudflare Super Administrator of the `taucetiproject.org` zone, with
  ashley@lean-fro.org, row C12): the `git.` DNS records, in the dashboard. Her Wrangler login cannot
  edit DNS.
- **The operator**: everything on urd, the queue and fleet freeze, the checks.

## What the live host runs

From `leanprover/fro-infra` `machines/tauceti-git/` (row F1) and the public API:

- Forgejo 17.0.2 from nixpkgs with two patches: `fix-model-init-funcs.patch` (tokens were re-hashed
  on every request) and `pr-list-stat.patch` (TauCetiProject/forgejo PR 2, `stat=false` on PR
  listings, used by the queue, workers and `forgejo_restore.py`).
- **SQLite** (`database.type = "sqlite3"`, `/var/lib/forgejo/data/forgejo.db`), run as user `git`
  (uid 2000) with home `/var/lib/forgejo`. NixOS paths: repositories in
  `/var/lib/forgejo/repositories`, custom files in `/var/lib/forgejo/custom`, the generated
  `app.ini` and the secret files `secret_key`, `internal_token`, `oauth2_jwt_secret` in
  `/var/lib/forgejo/custom/conf/`.
- Git over SSH through OpenSSH on port 22 as `git@git.taucetiproject.org` (repository `ssh_url`
  `ssh://git@git.taucetiproject.org/TauCetiProject/TauCeti.git`). Nothing in TauCetiWorker or
  TauCetiFleet uses SSH; the fleet, queue and mirror use HTTPS with tokens.
- nginx in front, Let's Encrypt via NixOS ACME, HTTP/2 off, 60 s proxy timeouts (fro-infra PR 31,
  180 s, is not merged), the archive refusal for crawlers.
- GitHub sign-in (authentication source `GitHub`, F4), registration disabled, LFS off, Actions
  off on every repository. Four public repositories: TauCetiProject/TauCeti (7.3 GB),
  kim-em/TauCeti and CBirkbeck/TauCeti (1.5 GB each), TauCetiProject/tauceti-claims.

urd mirrors these settings in `/etc/forgejo/app.ini` and nginx (F19, F20). Differences that stay:
the official Forgejo binary has neither patch and reports its version as `17.0.2+gitea-1.22.0`
rather than `17.0.2`; nginx on urd has 180 s proxy timeouts (decision 365); `[cron.git_gc_repos]`
is weekly with a 2 h timeout, as in fro-infra PR 31.

Before the final cutover, decide on the patches (section 4): without `pr-list-stat.patch`, every
listing the queue and workers make with `stat=false` runs one `git diff-tree` per PR again.

## 1. The rehearsal dump (Joscha or Sebastian, as root on tauceti-git)

`forgejo dump` copies SQLite's files as they are, which is not a consistent copy while Forgejo
runs, and its `forgejo-db.sql` does not load into urd's `sqlite3` 3.46 (the dump uses `unistr()`,
SQLite 3.50 and later). So the database also comes as a `.backup` copy, which SQLite makes
consistently while Forgejo runs. Run at a quiet time; the host is CPU-bound:

```sh
L=rehearsal
FORGEJO=$(systemctl show forgejo.service -P ExecStart | grep -o '/nix/store/[^ ;]*/bin/forgejo' | head -n1)
SQLITE=$(systemctl show forgejo-sqlite-analyze.service -P ExecStart | grep -o '/nix/store/[^ ;]*/bin/sqlite3' | head -n1)
install -d -o git -g git -m 700 /var/lib/forgejo/move
cd /var/lib/forgejo/move
runuser -u git -- env HOME=/var/lib/forgejo FORGEJO_WORK_DIR=/var/lib/forgejo FORGEJO_CUSTOM=/var/lib/forgejo/custom \
  nice -n 19 ionice -c3 "$FORGEJO" dump --config /var/lib/forgejo/custom/conf/app.ini \
  --type tar.zst --file /var/lib/forgejo/move/forgejo-dump-$L.tar.zst \
  --tempdir /var/lib/forgejo/move --skip-repo-archives
runuser -u git -- "$SQLITE" /var/lib/forgejo/data/forgejo.db ".backup /var/lib/forgejo/move/forgejo-$L.sqlite"
sha256sum forgejo-dump-$L.tar.zst forgejo-$L.sqlite > SHA256SUMS-$L
install -d -o kim -m 700 /home/kim/forgejo-move
mv forgejo-dump-$L.tar.zst forgejo-$L.sqlite SHA256SUMS-$L /home/kim/forgejo-move/
chown kim /home/kim/forgejo-move/*-$L*
chmod 600 /home/kim/forgejo-move/*-$L*
```

Expect about 11 GB. The dump holds `app.ini` and the secret files: it stays readable by `kim` only,
and is deleted from both hosts once the move is done (section 7).

Copy it to urd from chungus2 (urd pulls with the forwarded agent):

```sh
ssh -A kim@54.39.100.138 'scp kim@git.taucetiproject.org:forgejo-move/*-rehearsal* /var/lib/forgejo-move/ && cd /var/lib/forgejo-move && sha256sum -c SHA256SUMS-rehearsal'
```

## 2. Restore on urd

On urd. The same steps serve the final restore with `L=final`. They replace everything under
`/var/lib/forgejo` except `custom/templates/home.tmpl` (in the dump it is a dangling link into
`/nix/store`; urd has fro-infra's file):

```sh
L=rehearsal
sudo systemctl stop nginx forgejo
cd /var/lib/forgejo-move
rm -rf unpack-$L && mkdir -m 700 unpack-$L && tar --zstd -xf forgejo-dump-$L.tar.zst -C unpack-$L
sudo find /var/lib/forgejo/data /var/lib/forgejo/repositories -mindepth 1 -maxdepth 1 -exec rm -rf {} +
sudo rsync -a --exclude '/forgejo.db*' unpack-$L/data/ /var/lib/forgejo/data/
sudo rsync -a unpack-$L/repos/ /var/lib/forgejo/repositories/
sudo install -m 640 forgejo-$L.sqlite /var/lib/forgejo/data/forgejo.db
sudo rsync -a --exclude '/conf/' --exclude '/templates/home.tmpl' unpack-$L/custom/ /var/lib/forgejo/custom/
for f in secret_key internal_token oauth2_jwt_secret; do
  sudo install -o root -g git -m 640 unpack-$L/custom/conf/$f /etc/forgejo/$f
done
sudo chown -R git:git /var/lib/forgejo
sudo -u git sqlite3 /var/lib/forgejo/data/forgejo.db 'PRAGMA integrity_check;'
```

`integrity_check` must print `ok`. Compare live's settings with urd's without showing secrets, and
carry over anything urd lacks (sections and keys, not the secret lines):

```sh
sudo grep -vE '^\s*(SECRET_KEY|INTERNAL_TOKEN|JWT_SECRET|LFS_JWT_SECRET|PASSWD)\s*=' unpack-$L/app.ini | diff - /etc/forgejo/app.ini
```

Rewrite the hooks and `authorized_keys`, which name live's `/nix/store` binary, then start:

```sh
FJ='sudo -u git env HOME=/var/lib/forgejo FORGEJO_WORK_DIR=/var/lib/forgejo FORGEJO_CUSTOM=/var/lib/forgejo/custom /usr/local/bin/forgejo --config /etc/forgejo/app.ini'
cd / && $FJ admin regenerate hooks && $FJ admin regenerate keys
$FJ doctor check
sudo systemctl start forgejo nginx
journalctl -u forgejo -n 50 --no-pager
```

Both stay bound to 127.0.0.1 (`ss -tlnp`); urd's ufw admits only port 22.

## 3. Check it through an SSH tunnel (from chungus2)

The tunnel reaches urd's nginx, so the checks also cover the proxy. Tokens are sent from files in
headers and never appear on a command line:

```sh
ssh -fN -M -S /tmp/urd-tunnel -L 13000:127.0.0.1:80 kim@54.39.100.138
U=http://127.0.0.1:13000 L=https://git.taucetiproject.org
auth() { printf 'Authorization: token %s\n' "$(cat ~/.config/tauceti-forgejo/$1)"; }
total() { curl -s -D - -o /dev/null -H @<(auth admin-setup-token) "$1" | tr -d '\r' | awk -F': ' 'tolower($1)=="x-total-count" {print $2}'; }
for B in $L $U; do
  echo "== $B"
  curl -s $B/api/v1/version; echo
  echo "repos $(total "$B/api/v1/repos/search?limit=1")  users $(total "$B/api/v1/admin/users?limit=1")"
  echo "PRs $(total "$B/api/v1/repos/TauCetiProject/TauCeti/pulls?state=all&limit=1&stat=false")"
  curl -s -H @<(auth operator-token) "$B/api/v1/repos/TauCetiProject/TauCeti" | jq -c '{open_pr_counter, size}'
  curl -s -H @<(auth operator-token) "$B/api/v1/repos/TauCetiProject/TauCeti/issues?type=pulls&state=all&limit=5" | jq -c '[.[].number]'
  curl -s -H @<(auth operator-token) $B/api/v1/user | jq -r .login
  curl -s -H @<(auth mirror-reader-token) $B/api/v1/user | jq -r .login
  curl -s $B/user/login | grep -o 'oauth2/GitHub' | head -n1
done
```

Expect the same version apart from the suffix, the same repository and user counts, `kim-em` and
`tauceti-mirror-reader` from the two tokens, and `oauth2/GitHub` on the login page. In the
rehearsal, live is ahead by whatever happened after the dump: PRs numbered above urd's newest
were opened later. In the final round everything must be equal.

Refs, for each of the four repositories:

```sh
for R in TauCetiProject/TauCeti kim-em/TauCeti CBirkbeck/TauCeti TauCetiProject/tauceti-claims; do
  git ls-remote $L/$R.git | sort > /tmp/refs-live-${R//\//_}.txt
  git ls-remote $U/$R.git | sort > /tmp/refs-urd-${R//\//_}.txt
  echo "$R: live $(wc -l < /tmp/refs-live-${R//\//_}.txt) urd $(wc -l < /tmp/refs-urd-${R//\//_}.txt) differ $(comm -3 /tmp/refs-live-${R//\//_}.txt /tmp/refs-urd-${R//\//_}.txt | wc -l)"
done
python3 -I services/forgejo-mirror/forgejo_restore.py --base-url $U check
```

In the rehearsal the differing refs should all be ones moved after the dump (check a few against
the tauchonki mirror's reflog). `check` must report no broken refs.

Pushes (rehearsal only; the rehearsal copy is thrown away). A push runs the regenerated hooks:

```sh
d=$(mktemp -d) && git -C $d init -q && git -C $d commit -q --allow-empty -m 'urd rehearsal check'
GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.extraHeader GIT_CONFIG_VALUE_0="$(auth worker-token)" \
  git -C $d push $U/kim-em/TauCeti.git HEAD:refs/heads/urd-rehearsal-check
GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.extraHeader GIT_CONFIG_VALUE_0="$(auth worker-token)" \
  git -C $d push $U/kim-em/TauCeti.git :refs/heads/urd-rehearsal-check
rm -rf $d
```

Then time the queue's listing on both, the read 365 and 391 are about:

```sh
for B in $L $U; do for S in false true; do
  curl -s -o /dev/null -w "$B stat=$S %{http_code} %{time_total}s\n" -H @<(auth operator-token) \
    "$B/api/v1/repos/TauCetiProject/TauCeti/pulls?state=open&sort=recentupdate&stat=$S&limit=50"
done; done
```

On the official binary `stat=false` has no effect, so both urd lines cost the same; this shows what
the missing patch costs. Close the tunnel afterwards with
`ssh -S /tmp/urd-tunnel -O exit kim@54.39.100.138`.

Record the outcome (times, counts, anything that differed) in decision 392 before planning the
cutover. Stop urd's Forgejo again (`sudo systemctl stop nginx forgejo`) if it is not needed.

## 4. Before the cutover

- **Patches.** Either accept the official binary, or build 17.0.2 with fro-infra's two patches: the
  signed `forgejo-src-17.0.2.tar.gz` from the release page, patched, built with
  `TAGS="bindata timetzdata sqlite sqlite_unlock_notify" make backend` and the Go version its
  `go.mod` names, installed as `/usr/local/bin/forgejo-17.0.2-tauceti` with the `forgejo` link
  moved to it. Repeat the timing check with it.
- **DNS TTL.** A day ahead, Kim sets the `git.` A and AAAA records' TTL to 60 s (they are DNS-only,
  not proxied).
- **TLS.** Plan which way to get the certificate:
  - HTTP-01 (no credentials): `sudo apt-get install certbot python3-certbot-nginx`; at cutover,
    after the DNS switch and with port 80 open, `sudo certbot --nginx -d git.taucetiproject.org`.
    HTTPS fails for a minute or two between the switch and the certificate.
  - DNS-01 (before the cutover, no ports needed): Kim creates a Cloudflare API token limited to
    Zone DNS Edit on taucetiproject.org; on urd `sudo apt-get install python3-certbot-dns-cloudflare`,
    the token in `/etc/letsencrypt/cloudflare.ini` (mode 600), then
    `sudo certbot certonly --dns-cloudflare --dns-cloudflare-credentials /etc/letsencrypt/cloudflare.ini -d git.taucetiproject.org`.
    The certificate is ready before the switch, and renewals need no open port.
- **nginx for public traffic.** Prepare (do not enable) the public server block: `listen 80` and
  `listen [::]:80` redirecting to HTTPS, `listen 443 ssl` and `listen [::]:443 ssl` with the
  certificate, the same locations and timeouts as the localhost block, and no `http2` (fro-infra
  keeps it off until nginx 1.30.7; urd has 1.28.3).
- **Git over SSH.** OpenSSH on urd serves both admin logins and `git@`. Add, with David's agreement,
  `/etc/ssh/sshd_config.d/50-forgejo.conf`:

  ```
  Match User git
    AcceptEnv GIT_PROTOCOL
    AllowTcpForwarding no
    X11Forwarding no
    PermitTTY no
  ```

  then `sudo sshd -t && sudo systemctl reload ssh`. `forgejo admin regenerate keys` (section 2)
  writes `/var/lib/forgejo/.ssh/authorized_keys`. The host key differs from the old host's, so
  anyone cloning over SSH gets a host key warning; announce the new fingerprint
  (`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`).
- **Crawler limit.** `/etc/nginx/tauceti-git-anon-history-limit.proposal` on urd holds fro-infra
  PR 31's `limit_req` for anonymous history pages. It is a proposal, not enabled; Kim decides
  whether it goes live with the move. No `robots.txt` is added: Forgejo's built-in one already
  disallows those paths.
- **Announce** the window (Zulip and the TauCeti contributors) at least a day ahead, and agree a
  time with Joscha or Sebastian (final dump) and David (ports).

## 5. Cutover

Record the current settings first, to restore them in step 9:

```sh
curl -s https://queue.taucetiproject.org/status | jq '.settings | with_entries(select(.key|startswith("forgejo_")))' > /tmp/queue-forgejo-settings-before.json
for H in tauchonki chungus4 chungus5; do ssh $H cat .config/tauceti-fleet/host.json > /tmp/host-$H-before.json; done
```

1. **Freeze Forgejo writes from our side.** On tauchonki2 in `~/TauCetiQueue`:

   ```sh
   uv run tauceti-queue settings set forgejo_placement_enabled false
   uv run tauceti-queue settings set forgejo_admission_enabled false
   uv run tauceti-queue settings set forgejo_pr_build_enabled false
   ```

   and `POST /admin/evict-native` with `{}` if a live batch has Forgejo members (a staging dispatch
   pushes refs to Forgejo; [queue/mixed-sources.md](queue/mixed-sources.md), "Landing GitHub work
   while Forgejo is unavailable"). Then route the fleet's workers off Forgejo. On each host with
   Forgejo slots (H3: tauchonki, chungus4, chungus5), set every Forgejo routing count in its saved
   host.json to 0 in one command, with the preference counts that depend on them, which the CLI
   refuses to leave larger than the slots they cover:

   ```sh
   tauceti-fleet workers HOST --forgejo-workers 0 --both-forge-workers 0 \
     --forgejo-first-workers 0 --github-first-workers 0 --review-first-workers 0
   ```

   Maintenance slots (`--maintenance-workers`) still read and review on both forges; while Forgejo
   is down they fail those reads and retry. Setting them to 0 too stops that, at the cost of their
   GitHub maintenance work. Restart the fleet's workers as in [forgejo-restore.md](forgejo-restore.md)
   step 2 so none stays waiting on a Forgejo survey. GitHub work continues throughout.
2. **Capture the live refs** once workers have stopped writing: run the `git ls-remote` loop of
   section 3 against `$L` only and keep the files.
3. **Stop the old Forgejo and dump** (Joscha or Sebastian): `systemctl stop forgejo`, then section 1
   with `L=final`. With Forgejo stopped, the dump and the `.backup` copy are consistent. Leave it
   stopped; nginx there answers 502 from now on.
4. **Restore** on urd: section 2 with `L=final`.
5. **Check** through the tunnel: section 3 without the push. Refs must equal the files from step 2,
   and every count must equal live's last values. Stop here and use section 6 if anything differs.
6. **Open urd**: enable the public nginx server block (section 4), `sudo nginx -t && sudo systemctl
   reload nginx`; David opens 80 and 443 (`ufw allow 80/tcp`, `ufw allow 443/tcp`). Enable the
   units so they survive a reboot: `sudo systemctl enable forgejo nginx`.
7. **Switch DNS**: Kim changes `git.` to A 54.39.100.138 and AAAA 2607:5300:203:378a:: (DNS-only).
   Check with `dig +short git.taucetiproject.org A AAAA @1.1.1.1`. With HTTP-01, run certbot now.
8. **Check from outside**: `curl -s https://git.taucetiproject.org/api/v1/version` over IPv4 and
   IPv6 (`curl -4`, `curl -6`), a GitHub sign-in in a browser, `git ls-remote` against the step 2
   files, and `git ls-remote ssh://git@git.taucetiproject.org/TauCetiProject/TauCeti.git` with a key
   registered on Forgejo.
9. **Unfreeze**: set the three queue settings back to the values in
   `/tmp/queue-forgejo-settings-before.json`, restore each host's routing counts from its
   `host-*-before.json`, and restart the fleet's workers. Then
   check, as after a restore: staging dispatches batches with Forgejo members, workers reach roadmap
   selection, the queue's main synchronization brings Forgejo main to GitHub main, and the tauchonki
   mirror's next run succeeds
   (`systemctl --user is-failed tauceti-forgejo-mirror.service` on tauchonki).

The freeze lasts from step 1 to step 9: about an hour, most of it the dump, copy and restore.

## 6. Fallback

Before step 7 (DNS still on the old host): Joscha or Sebastian start the old Forgejo again, and
step 9 unfreezes. Nothing written to urd has to be kept.

After step 7: switch `git.` back to A 158.69.179.211 and AAAA 2607:5300:205:200::fc63, ask for
the old Forgejo to be started, stop urd's (`sudo systemctl stop nginx forgejo`), and ask David
to close 80 and 443 again. Git refs pushed to urd meanwhile are in the tauchonki mirror and go back with [forgejo-restore.md](forgejo-restore.md) step 4; PRs,
reviews and comments made on urd are lost. Keep the old host's data untouched until the move is
declared done (section 7), so this stays possible.

## 7. After the move

- Ask Joscha or Sebastian to disable `services.forgejo` for `tauceti-git` in fro-infra: a later
  `nixos-rebuild` of that host would otherwise start the old Forgejo again, and clients with stale
  DNS would write to it. Keep its `/var/lib/forgejo` for two weeks, then let them retire the host.
- Delete the dumps: `/home/kim/forgejo-move` on the old host, `/var/lib/forgejo-move` on urd.
- Add a database backup on urd (F17 has none): a daily `sqlite3 .backup` and `forgejo dump` to
  `/var/lib/forgejo-backup` on the root disk, copied off the host.
- Update [production-config.md](production-config.md): F1, F2 and F3 to urd and `/etc/forgejo/app.ini`,
  F19 and F20 to their live state, C12 to the new addresses.
