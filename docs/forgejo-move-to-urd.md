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

Before the final cutover, decide which binary goes public (section 4): 17.0.3 (10 Dec 2026) has
security fixes, and without `pr-list-stat.patch` every listing the queue and workers make with
`stat=false` runs one `git diff-tree` per PR again. Rehearse with the binary that will go public.

## 1. The rehearsal dump (Joscha or Sebastian, as root on tauceti-git)

Blocks that start with `set -euo pipefail` stop at the first failure; run each in a fresh `bash`,
so that ends only that shell.

`forgejo dump` copies SQLite's files as they are, which is not a consistent copy while Forgejo
runs, and its `forgejo-db.sql` does not load into urd's `sqlite3` 3.46 (the dump uses `unistr()`,
SQLite 3.50 and later). So the database also comes as a `.backup` copy, which SQLite makes
consistently while Forgejo runs. A list of every repository's refs, read on the server, comes
with them; in the final round it is the baseline urd must match. Run at a quiet time; the host is
CPU-bound:

```sh
set -euo pipefail
ROUND=rehearsal
FORGEJO=$(systemctl show forgejo.service -P ExecStart | grep -o '/nix/store/[^ ;]*/bin/forgejo' | head -n1)
SQLITE=$(systemctl show forgejo-sqlite-analyze.service -P ExecStart | grep -o '/nix/store/[^ ;]*/bin/sqlite3' | head -n1)
install -d -o git -g git -m 700 /var/lib/forgejo/move
cd /var/lib/forgejo/move
runuser -u git -- env HOME=/var/lib/forgejo FORGEJO_WORK_DIR=/var/lib/forgejo FORGEJO_CUSTOM=/var/lib/forgejo/custom \
  nice -n 19 ionice -c3 "$FORGEJO" dump --config /var/lib/forgejo/custom/conf/app.ini \
  --type tar.zst --file /var/lib/forgejo/move/forgejo-dump-$ROUND.tar.zst \
  --tempdir /var/lib/forgejo/move --skip-repo-archives
runuser -u git -- "$SQLITE" /var/lib/forgejo/data/forgejo.db ".backup /var/lib/forgejo/move/forgejo-$ROUND.sqlite"
for r in /var/lib/forgejo/repositories/*/*.git; do
  echo "== ${r#/var/lib/forgejo/repositories/}"
  runuser -u git -- git -C "$r" for-each-ref --format='%(objectname) %(refname)' | sort
done > refs-$ROUND.txt
sha256sum forgejo-dump-$ROUND.tar.zst forgejo-$ROUND.sqlite refs-$ROUND.txt > SHA256SUMS-$ROUND
install -d -o kim -m 700 /home/kim/forgejo-move
mv forgejo-dump-$ROUND.tar.zst forgejo-$ROUND.sqlite refs-$ROUND.txt SHA256SUMS-$ROUND /home/kim/forgejo-move/
chown kim /home/kim/forgejo-move/*-$ROUND*
chmod 600 /home/kim/forgejo-move/*-$ROUND*
```

Expect about 11 GB. The dump holds `app.ini` and the secret files: it stays readable by `kim` only,
and is deleted from both hosts once the move is done (section 7).

Copy it to urd from chungus2 (urd pulls with the forwarded agent), with `ROUND` set to the round:

```sh
ROUND=rehearsal
ssh -A kim@54.39.100.138 "scp 'kim@git.taucetiproject.org:forgejo-move/*-$ROUND*' /var/lib/forgejo-move/ && cd /var/lib/forgejo-move && sha256sum -c SHA256SUMS-$ROUND"
```

## 2. Restore on urd

On urd. The same steps serve the final restore with `ROUND=final`. First unpack and check
everything while the current install is untouched; the block stops at the first failure. The root
disk has room for the archive, the unpacked copy and the installed copy (about 35 GB together):

```sh
set -euo pipefail
ROUND=rehearsal
cd /var/lib/forgejo-move
sha256sum -c SHA256SUMS-$ROUND
rm -rf unpack-$ROUND && mkdir -m 700 unpack-$ROUND
tar --zstd -xf forgejo-dump-$ROUND.tar.zst -C unpack-$ROUND
test "$(sqlite3 forgejo-$ROUND.sqlite 'PRAGMA integrity_check;')" = ok
for f in secret_key internal_token oauth2_jwt_secret; do test -s unpack-$ROUND/custom/conf/$f; done
test -d unpack-$ROUND/repos/taucetiproject/tauceti.git
```

Compare live's settings with urd's without showing secrets, and carry over anything urd lacks
(sections and keys, not the secret lines):

```sh
grep -vE '^\s*(SECRET_KEY|INTERNAL_TOKEN|JWT_SECRET|LFS_JWT_SECRET|PASSWD)\s*=' unpack-$ROUND/app.ini | diff - <(sudo cat /etc/forgejo/app.ini)
```

Then replace the install. This keeps `custom/templates/home.tmpl` (in the dump it is a dangling
link into `/nix/store`; urd has fro-infra's file) and `/etc/forgejo/app.ini`, and takes live's
secrets. Forgejo 17 keeps its git hooks centrally under `data/home` and writes them at start, so no
per-repository hook needs rewriting:

```sh
sudo systemctl stop nginx forgejo
sudo find /var/lib/forgejo/data /var/lib/forgejo/repositories -mindepth 1 -maxdepth 1 -exec rm -rf {} +
sudo rsync -a --exclude '/forgejo.db*' unpack-$ROUND/data/ /var/lib/forgejo/data/
sudo rsync -a unpack-$ROUND/repos/ /var/lib/forgejo/repositories/
sudo install -m 640 forgejo-$ROUND.sqlite /var/lib/forgejo/data/forgejo.db
sudo rsync -a --exclude '/conf/' --exclude '/templates/home.tmpl' unpack-$ROUND/custom/ /var/lib/forgejo/custom/
for f in secret_key internal_token oauth2_jwt_secret; do
  sudo install -o root -g git -m 640 unpack-$ROUND/custom/conf/$f /etc/forgejo/$f
done
sudo chown -R git:git /var/lib/forgejo
for r in /var/lib/forgejo/repositories/*/*.git; do
  echo "== ${r#/var/lib/forgejo/repositories/}"
  sudo -u git git -C "$r" for-each-ref --format='%(objectname) %(refname)' | sort
done > refs-$ROUND-urd.txt
diff refs-$ROUND.txt refs-$ROUND-urd.txt && echo refs-equal
for r in /var/lib/forgejo/repositories/*/*.git; do sudo -u git git -C "$r" fsck --connectivity-only --no-progress; done
FJ='sudo -u git env HOME=/var/lib/forgejo FORGEJO_WORK_DIR=/var/lib/forgejo FORGEJO_CUSTOM=/var/lib/forgejo/custom /usr/local/bin/forgejo --config /etc/forgejo/app.ini'
cd / && $FJ doctor check
sudo systemctl start forgejo nginx
journalctl -u forgejo -n 50 --no-pager
sudo -u git git config -f /var/lib/forgejo/data/home/.gitconfig core.hooksPath
```

The ref lists must be equal (they come from the same files), `fsck` must report no missing
objects, and `core.hooksPath` must point into `/var/lib/forgejo/data/home/hooks`.

During the rehearsal `SSH_CREATE_AUTHORIZED_KEYS_FILE = false` in `/etc/forgejo/app.ini` leaves
`/var/lib/forgejo/.ssh/authorized_keys` absent, so nobody reaches the copy over urd's open port 22;
HTTP stays on 127.0.0.1 (`ss -tlnp`) behind ufw. The live instance has no webhooks or push mirrors
(F15) and urd's mailer is off, so the copy sends nothing out.

## 3. Check it through an SSH tunnel (from chungus2)

The tunnel reaches urd's nginx, so the checks also cover the proxy. Tokens are sent from files in
headers and never appear on a command line:

```sh
ssh -fN -M -S /tmp/urd-tunnel -L 13000:127.0.0.1:80 kim@54.39.100.138
U=http://127.0.0.1:13000 L=https://git.taucetiproject.org
auth() { printf 'Authorization: token %s\n' "$(cat ~/.config/tauceti-forgejo/$1)"; }
total() { curl -fsS -D - -o /dev/null -H @<(auth admin-setup-token) "$1" | tr -d '\r' | awk -F': ' 'tolower($1)=="x-total-count" {print $2}'; }
for B in $L $U; do
  echo "== $B"
  curl -fsS $B/api/v1/version; echo
  echo "repos $(total "$B/api/v1/repos/search?limit=1")  users $(total "$B/api/v1/admin/users?limit=1")"
  echo "PRs $(total "$B/api/v1/repos/TauCetiProject/TauCeti/pulls?state=all&limit=1&stat=false")"
  curl -fsS -H @<(auth operator-token) "$B/api/v1/repos/TauCetiProject/TauCeti" | jq -c '{open_pr_counter, size}'
  curl -fsS -H @<(auth operator-token) "$B/api/v1/repos/TauCetiProject/TauCeti/issues?type=pulls&state=all&limit=5" | jq -c '[.[].number]'
  curl -fsS -H @<(auth operator-token) $B/api/v1/user | jq -r .login
  curl -fsS -H @<(auth mirror-reader-token) $B/api/v1/user | jq -r .login
  curl -fsS $B/user/login | grep -o 'oauth2/GitHub' | head -n1
done
```

Expect the same version apart from the suffix, the same repository and user counts, `kim-em` and
`tauceti-mirror-reader` from the two tokens, and `oauth2/GitHub` on the login page. In the
rehearsal, live is ahead by whatever happened after the dump: PRs numbered above urd's newest
were opened later. In the final round the old host is stopped, so run the loop with `$U` only and
compare with the values Joscha or Sebastian read from the stopped database (section 5, step 3).

Refs as clients see them, for each repository in the ref list (empty or failed listings stop
the loop):

```sh
set -o pipefail
for R in TauCetiProject/TauCeti kim-em/TauCeti CBirkbeck/TauCeti TauCetiProject/tauceti-claims; do
  f=${R//\//_}
  git ls-remote $U/$R.git | sort > /tmp/urd-$f.txt && test -s /tmp/urd-$f.txt || { echo "$R: listing failed"; break; }
  git ls-remote $L/$R.git | sort > /tmp/live-now-$f.txt || echo "$R: live listing failed"
  echo "$R: urd $(wc -l < /tmp/urd-$f.txt), live now $(wc -l < /tmp/live-now-$f.txt), differ $(comm -3 /tmp/live-now-$f.txt /tmp/urd-$f.txt | wc -l)"
done
python3 -I services/forgejo-mirror/forgejo_restore.py --base-url $U check
```

In the rehearsal the differing refs should all be ones moved after the dump (check a few against
the tauchonki mirror's reflog). In the final round live is stopped; section 2's server-side
comparison with the baseline is the one that counts. `check` must report no broken refs.

Pushes (rehearsal only; the rehearsal copy is thrown away). The branch must then show in the API,
which proves the hooks ran and Forgejo processed the push:

```sh
d=$(mktemp -d) && git -C $d init -q && git -C $d commit -q --allow-empty -m 'urd rehearsal check'
GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.extraHeader GIT_CONFIG_VALUE_0="$(auth worker-token)" \
  git -C $d push $U/kim-em/TauCeti.git HEAD:refs/heads/urd-rehearsal-check
sleep 5; curl -fsS -H @<(auth operator-token) $U/api/v1/repos/kim-em/TauCeti/branches/urd-rehearsal-check | jq -r .commit.id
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
the missing patch costs. A single request says little about capacity: also run 20 of the
`stat=false` listings at once against urd (`xargs -P 20`) and note the slowest, which must stay well
under the queue's and workers' 120 s client timeouts. Close the tunnel afterwards with
`ssh -S /tmp/urd-tunnel -O exit kim@54.39.100.138`.

Record the outcome (times, counts, anything that differed) in decision 392 before planning the
cutover. Stop urd's Forgejo again (`sudo systemctl stop nginx forgejo`) if it is not needed.

## 4. Before the cutover

- **Binary.** Live runs 17.0.2 with two patches; 17.0.3 (10 Dec 2026) has security fixes. Choose
  one of: the official 17.0.3 release (verified as 17.0.2 was, F19), or 17.0.3 built with
  fro-infra's two patches (the signed `forgejo-src-17.0.3.tar.gz`, patched, built with
  `TAGS="bindata timetzdata sqlite sqlite_unlock_notify" make backend` and the Go version its
  `go.mod` names). Install it as `/usr/local/bin/forgejo-<version>` and move the `forgejo` link to
  it. A minor version starts on a 17.0.2 database without manual steps, but rerun section 3 with
  the chosen binary on the rehearsal copy, including a browser GitHub sign-in if possible, before
  the cutover.
- **DNS TTL.** A day ahead, Kim sets the `git.` A and AAAA records' TTL to 60 s (they are DNS-only,
  not proxied).
- **TLS.** Prefer DNS-01, which gets the certificate before the cutover with no open port: Kim
  creates a Cloudflare API token limited to Zone DNS Edit on taucetiproject.org; on urd
  `sudo apt-get install certbot python3-certbot-dns-cloudflare`, the token in
  `/etc/letsencrypt/cloudflare.ini` (mode 600), then
  `sudo certbot certonly --dns-cloudflare --dns-cloudflare-credentials /etc/letsencrypt/cloudflare.ini -d git.taucetiproject.org --deploy-hook 'systemctl reload nginx'`.
  The deploy hook reloads nginx after each renewal; `sudo certbot renew --dry-run` checks it.
  Without a token, use HTTP-01 at cutover: `sudo apt-get install certbot python3-certbot-nginx`,
  first a port-80-only public server block, and after the DNS switch with port 80 open
  `sudo certbot --nginx -d git.taucetiproject.org`, which adds the 443 listener. HTTPS then fails for
  the minutes between the switch and the certificate.
- **nginx for public traffic.** Prepare (do not enable) the public server block: `listen 80` and
  `listen [::]:80` redirecting to HTTPS, `listen 443 ssl` and `listen [::]:443 ssl` with the
  certificate, the same locations and timeouts as the localhost block, and no `http2` (fro-infra
  keeps it off until nginx 1.30.7; urd has 1.28.3). Changing listeners needs
  `sudo systemctl restart nginx`, not a reload; check with `ss -tlnp` that it listens on both
  addresses.
- **Git over SSH.** OpenSSH on urd serves both admin logins and `git@`. Add, with David's agreement,
  `/etc/ssh/sshd_config.d/50-forgejo.conf`:

  ```
  Match User git
    AcceptEnv GIT_PROTOCOL
    AllowTcpForwarding no
    X11Forwarding no
    PermitTTY no
  ```

  then `sudo sshd -t && sudo systemctl reload ssh`. At cutover (section 5, step 6),
  `SSH_CREATE_AUTHORIZED_KEYS_FILE` goes back to true and `forgejo admin regenerate keys` writes
  `/var/lib/forgejo/.ssh/authorized_keys`. The host key differs from the old host's, so
  anyone cloning over SSH gets a host key warning; announce the new fingerprint
  (`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`).
- **Crawler limit.** `/etc/nginx/tauceti-git-anon-history-limit.proposal` on urd holds fro-infra
  PR 31's `limit_req` for anonymous history pages. It is a proposal, not enabled; Kim decides
  whether it goes live with the move. No `robots.txt` is added: Forgejo's built-in one already
  disallows those paths.
- **The old host's fence.** At cutover the old Forgejo is stopped, and a reboot or a
  `nixos-rebuild` would start it again. Agree with Joscha or Sebastian on a fro-infra change setting
  `services.forgejo.enable = false` for `tauceti-git`, ready to deploy right after the final dump.
- **Announce** the window (Zulip and the TauCeti contributors) at least a day ahead, and agree a
  time with Joscha or Sebastian (final dump) and David (ports).

## 5. Cutover

Record the current settings first, to restore them in step 9:

```sh
curl -s https://queue.taucetiproject.org/status | jq '.settings | with_entries(select(.key|startswith("forgejo_")))' > /tmp/queue-forgejo-settings-before.json
for H in tauchonki chungus4 chungus5; do ssh $H cat .config/tauceti-fleet/host.json > /tmp/host-$H-before.json; done
```

1. **Quiet our writers.** This avoids failed work while Forgejo is stopped; the fence itself is
   step 3. On tauchonki2 in `~/TauCetiQueue`:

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

   Workers pick this up between rounds; wait until no round on those hosts is working on a Forgejo
   PR. Maintenance slots (`--maintenance-workers`) still read and review on both forges; while
   Forgejo is down they fail those reads and retry. Setting them to 0 too stops that, at the cost
   of their GitHub maintenance work. GitHub work continues throughout.
2. **What still writes.** The queue's main synchronization still pushes Forgejo main after each
   GitHub landing, the team, claims and reviewers syncs on tauchonki2 still run, and contributors
   can push. Stopping the old Forgejo in step 3 fences all of them; the main synchronization stays
   pending and catches up in step 9, and the syncs fail a run and retry.
3. **Stop the old Forgejo and dump** (Joscha or Sebastian): `systemctl stop forgejo`, then section 1
   with `ROUND=final`. With Forgejo stopped, the dump, the `.backup` copy and `refs-final.txt` are
   consistent; `refs-final.txt` is the baseline. Also ask for the counts the API checks compare,
   read from the stopped database:
   `"$SQLITE" /var/lib/forgejo/data/forgejo.db 'select count(*) from repository; select count(*) from user; select count(*) from pull_request; select max("index") from issue;'`.
   Then deploy the fro-infra change that keeps it off (section 4). nginx there answers 502 from now
   on.
4. **Restore** on urd: section 2 with `ROUND=final`.
5. **Check** through the tunnel: section 3 without the push, `$U` only. The server-side refs must
   equal `refs-final.txt` and the counts must equal step 3's. Stop here and use section 6 if
   anything differs.
6. **Open urd**: set `SSH_CREATE_AUTHORIZED_KEYS_FILE = true` in `/etc/forgejo/app.ini`, run
   `$FJ admin regenerate keys` (section 2) and restart Forgejo; enable the public nginx server block
   (section 4) and `sudo nginx -t && sudo systemctl restart nginx`; David opens 80 and 443
   (`ufw allow 80/tcp`, `ufw allow 443/tcp`). With a DNS-01 certificate, check both addresses
   before DNS moves:
   `curl -fsS --resolve git.taucetiproject.org:443:54.39.100.138 https://git.taucetiproject.org/api/v1/version`
   and the same with `[2607:5300:203:378a::]`. Enable the units so they survive a reboot:
   `sudo systemctl enable forgejo nginx`.
7. **Switch DNS**: Kim changes `git.` to A 54.39.100.138 and AAAA 2607:5300:203:378a:: (DNS-only).
   Check with `dig +short A git.taucetiproject.org @1.1.1.1` and
   `dig +short AAAA git.taucetiproject.org @1.1.1.1`. With HTTP-01, run certbot now.
8. **Check from outside**: `curl -fsS https://git.taucetiproject.org/api/v1/version` over IPv4 and
   IPv6 (`curl -4`, `curl -6`), a GitHub sign-in in a browser, `git ls-remote` of the four
   repositories against `refs-final.txt`, and
   `git ls-remote ssh://git@git.taucetiproject.org/TauCetiProject/TauCeti.git` with a key
   registered on Forgejo.
9. **Unfreeze**: set the three queue settings back to the values in
   `/tmp/queue-forgejo-settings-before.json` and restore each host's routing counts from its
   `host-*-before.json`. Then check, as after a restore: staging dispatches batches with Forgejo
   members, workers reach roadmap selection rather than `source survey unavailable`, the queue's
   main synchronization brings Forgejo main to GitHub main, and the tauchonki mirror's next run
   succeeds (`systemctl --user is-failed tauceti-forgejo-mirror.service` on tauchonki).

The freeze lasts from step 1 to step 9: about an hour, most of it the dump, copy and restore.

## 6. Fallback

Before step 6 (nothing can reach urd yet): Joscha or Sebastian start the old Forgejo again (and
hold back the fro-infra change), and step 9 unfreezes. Nothing on urd has to be kept.

After step 6, urd may have taken writes, and the old host must not take any until they are
reconciled:

1. Fence urd first: `sudo systemctl stop nginx forgejo`, and ask David to close 80 and 443.
2. Take a quiesced copy on urd: `sqlite3 .backup` of the database and the ref list of every
   repository, as in section 1.
3. Kim decides how to carry writes back. Git refs can be pushed to the old host from urd's copy, but
   `forgejo_restore.py` only fills in missing refs (it leaves a ref that moved alone and replays no
   deletion), and the tauchonki mirror does not cover `tauceti-claims`. PRs, reviews, comments and
   accounts made on urd have no way back. If they cannot be recovered, only Kim can decide to
   discard them.
4. Then switch `git.` back to A 158.69.179.211 and AAAA 2607:5300:205:200::fc63, and ask for the
   old Forgejo to be started again (reverting the fro-infra change).

Keep the old host's data untouched until the move is declared done (section 7), so this stays
possible.

## 7. After the move

- The old host keeps `/var/lib/forgejo` for two weeks with Forgejo disabled (step 3), then
  Joscha or Sebastian retire it.
- Once that backup has been restored elsewhere, delete the dumps: `/home/kim/forgejo-move` on the
  old host, `/var/lib/forgejo-move` on urd.
- Add a backup on urd (F17 has none): a daily `sqlite3 .backup` and `forgejo dump` to
  `/var/lib/forgejo-backup` on the root disk, copied off the host, together with `/etc/forgejo`
  (the dump does not hold urd's secret files). Test a restore from it on another machine before
  deleting the final dump.
- Update [production-config.md](production-config.md): F1, F2 and F3 to urd and `/etc/forgejo/app.ini`,
  F19 and F20 to their live state, C12 to the new addresses.
