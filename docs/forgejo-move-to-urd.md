# Moving Forgejo to urd

Decision 392 (option B, 16 Dec 2026) moves git.taucetiproject.org from the 8 vCPU host
`tauceti-git` (158.69.179.211, NixOS, root: Joscha and Sebastian) to urd (54.39.100.138, Ubuntu
26.04, 96 threads, 125 GiB, owned by David Roe, `kim` has sudo). It goes in two rounds: a rehearsal
dump restored on urd that nobody writes to, checked against the live site, then a final dump under a
write freeze and a DNS switch. Production configuration rows F19 and F20 in
[production-config.md](production-config.md) record what is installed on urd.

The rehearsal ran on 18 Dec 2026: the copy on urd matched live as of the dump, and push, hooks,
tokens, GitHub sign-in and `forgejo_restore.py check` worked on it. The sections below include
what it found: `forgejo dump` does not work on the loaded live host, so section 1 copies the files
itself; the restore loops run as `git`; the database goes back to WAL mode; and three checks in
section 3 used endpoints their tokens cannot read.

Who does what:

- **Joscha or Sebastian** (who run `tauceti-git`): deploying the fro-infra change that keeps the
  old Forgejo off after the cutover, and later retiring it in `leanprover/fro-infra`.
- **David** (urd's owner): opens TCP 80 and 443 in urd's ufw at cutover. SSH (22) is already open.
  `/scratch` and the `norn` account are his workers' and are not touched.
- **Kim** (Cloudflare Super Administrator of the `taucetiproject.org` zone, with
  ashley@lean-fro.org, row C12): the `git.` DNS records, in the dashboard. Her Wrangler login cannot
  edit DNS.
- **The operator**: both dumps and stopping the old Forgejo (chungus2's key logs in as `root` on
  `tauceti-git` since 18 Dec 2026), everything on urd, the queue and fleet freeze, the checks.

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
nginx on urd has 180 s proxy timeouts (decision 365); `[cron.git_gc_repos]` is weekly with a 2 h
timeout, as in fro-infra PR 31. urd runs Forgejo 17.0.2 built with both patches (section 4), which
reports `17.0.2` like the old host; the official binary has neither patch and reports
`17.0.2+gitea-1.22.0`, and without `pr-list-stat.patch` every listing the queue and workers make
with `stat=false` runs one `git diff-tree` per PR again. Rehearse with the binary that will go
public.

## 1. The dump (as root on tauceti-git)

The same steps serve the rehearsal and, with `ROUND=final`, the final copy at cutover.

`forgejo dump` does not work here. While Forgejo runs it fails when the live bleve issue index
deletes a file it is reading; with `--skip-index` its SQL export crawled at about 19 MB/min of a
2.8 GB database on the loaded host, and that SQL does not load into urd's `sqlite3` 3.46 anyway
(it uses `unistr()`, SQLite 3.50 and later). So the dump is a tar of `custom/`, `data/` and
`repositories/` in `forgejo dump`'s layout (`app.ini`, `custom/`, `data/`, `repos/`), leaving out
the search indexes (urd rebuilds them on start), queues, temporary files, repository archives and
the live database files. The database comes as a `VACUUM INTO` copy, which reads one consistent
snapshot; `sqlite3 .backup` copies 100 pages at a time and restarts whenever Forgejo writes, so
under constant writes it may never finish. A list of every repository's refs, read on the server,
and the counts the API checks compare come with them; in the final round they are the baseline urd
must match.

Write the script once, as root on tauceti-git. With `ROUND=rehearsal` it tolerates files that
change or vanish while Forgejo runs; with `ROUND=final` (Forgejo stopped) any such warning fails
it:

```sh
cat > /root/forgejo-move-dump.sh <<'SCRIPT'
#!/usr/bin/env bash
set -euo pipefail
: "${ROUND:?}"
export LC_ALL=C
SQLITE=$(systemctl show forgejo-sqlite-analyze.service -P ExecStart | grep -o '/nix/store/[^ ;]*/bin/sqlite3' | head -n1)
t() { echo "$(date -u +%FT%TZ) $*"; }
install -d -o git -g git -m 700 /var/lib/forgejo/move
cd /var/lib/forgejo/move
umask 077
if [ "$ROUND" = final ]; then
  LIVE_OPTS=() THREADS=0 TAR_OK=0
else
  LIVE_OPTS=(--warning=no-file-changed --warning=no-file-removed --ignore-failed-read) THREADS=2 TAR_OK=1
fi
F="forgejo-$ROUND.sqlite refs-$ROUND.txt counts-$ROUND.txt"
rm -f forgejo-dump-$ROUND.tar.zst /home/kim/forgejo-move/*-$ROUND*
if [ "${TAR:-yes}" = yes ]; then
t start-tar
set +e
tar -C /var/lib/forgejo -cf - "${LIVE_OPTS[@]}" \
  --exclude='./data/forgejo.db' --exclude='./data/forgejo.db-*' --exclude='./data/indexers' \
  --exclude='./data/repo-archive' --exclude='./data/tmp' --exclude='./data/queues' \
  --transform='s|^\./custom/conf/app\.ini$|./app.ini|' --transform='s|^\./repositories|./repos|' \
  ./custom ./data ./repositories \
  | zstd -q -f -1 -T"$THREADS" -o forgejo-dump-$ROUND.tar.zst
st=("${PIPESTATUS[@]}")
set -e
t end-tar "tar=${st[0]} zstd=${st[1]}"
{ [ "${st[0]}" -le "$TAR_OK" ] && [ "${st[1]}" -eq 0 ]; } || { t FAILED-tar; exit 1; }
F="forgejo-dump-$ROUND.tar.zst $F"
fi
rm -f forgejo-$ROUND.sqlite
runuser -u git -- "$SQLITE" /var/lib/forgejo/data/forgejo.db "VACUUM INTO '/var/lib/forgejo/move/forgejo-$ROUND.sqlite'"
t end-sqlite
"$SQLITE" -readonly forgejo-$ROUND.sqlite > counts-$ROUND.txt <<'SQL'
select 'repos', count(*) from repository;
select 'users', count(*) from user where type = 0;
select 'PRs', count(*) from pull_request p join issue i on i.id = p.issue_id join repository r on r.id = i.repo_id
  where r.lower_name = 'tauceti' and lower(r.owner_name) = 'taucetiproject';
select 'newest', max(i."index") from issue i join repository r on r.id = i.repo_id
  where r.lower_name = 'tauceti' and lower(r.owner_name) = 'taucetiproject';
SQL
for r in /var/lib/forgejo/repositories/*/*.git; do
  echo "== ${r#/var/lib/forgejo/repositories/}"
  runuser -u git -- git -C "$r" for-each-ref --format='%(objectname) %(refname)' | LC_ALL=C sort
done > refs-$ROUND.txt
t end-refs
sha256sum $F > SHA256SUMS-$ROUND
install -d -o kim -m 700 /home/kim/forgejo-move
mv $F SHA256SUMS-$ROUND /home/kim/forgejo-move/
chown kim /home/kim/forgejo-move/*-$ROUND*
chmod 600 /home/kim/forgejo-move/*-$ROUND*
t done
SCRIPT
```

Run it as a transient system service, not in the ssh session. With cgroup v2's CPU controller on,
`user.slice` and `system.slice` get equal shares, so even a `nice -n 19` job in a root ssh session
can take up to half the CPU from Forgejo. NixOS units have no `PATH` by default. In the rehearsal
(live host, CPU-bound) cap it:

```sh
ROUND=rehearsal UNIT=forgejo-move-rehearsal-$(date +%H%M%S)
systemd-run --unit=$UNIT --slice=system.slice --collect \
  -p CPUWeight=10 -p CPUQuota=100% -p IOWeight=10 -p Nice=19 -p IOSchedulingClass=idle \
  -E PATH=/run/wrappers/bin:/run/current-system/sw/bin -E ROUND=$ROUND \
  bash /root/forgejo-move-dump.sh
journalctl -fu $UNIT
```

In the final round Forgejo is stopped, so drop the caps and let it run at full speed:

```sh
ROUND=final UNIT=forgejo-move-final-$(date +%H%M%S)
systemd-run --unit=$UNIT --slice=system.slice --collect \
  -E PATH=/run/wrappers/bin:/run/current-system/sw/bin -E ROUND=$ROUND \
  bash /root/forgejo-move-dump.sh
journalctl -fu $UNIT
```

Each run gets its own unit name, so the journal shows only this run. It is done when the journal
shows `done`; any failure ends the unit with a nonzero status there instead. The script removes
the round's earlier output first, so a rerun starts clean. In the rehearsal, under a load of 45 to 70 on 8 vCPUs with these caps, the tar took
11 min 38 s (11.25 GB from 17 GB of repositories), `VACUUM INTO` 23 s (2.76 GB), the ref list
1 s and the sums 80 s: 13 min 22 s and 14 GB in all, and live's load stayed in its usual range.
With Forgejo stopped and no caps the disk is the limit; expect 5 to 8 minutes. The dump holds
`app.ini` and the secret files: it stays readable by `kim` only, and is deleted from both hosts
once the move is done (section 7).

Copy it to urd from chungus2 as one tar stream, then check the sums on urd (119 s in the
rehearsal, about 117 MB/s):

```sh
set -o pipefail
ROUND=rehearsal
ssh kim@54.39.100.138 "rm -f /var/lib/forgejo-move/*-$ROUND.tar.zst /var/lib/forgejo-move/*-$ROUND.sqlite /var/lib/forgejo-move/*-$ROUND.txt /var/lib/forgejo-move/SHA256SUMS-$ROUND"
ssh kim@git.taucetiproject.org "set -e; cd forgejo-move; tar -cf - SHA256SUMS-$ROUND \$(awk '{print \$2}' SHA256SUMS-$ROUND)" \
  | ssh kim@54.39.100.138 "tar -C /var/lib/forgejo-move -xf - && cd /var/lib/forgejo-move && sha256sum -c SHA256SUMS-$ROUND" \
  && echo copy-ok
```

### Optional: pre-seeding urd to shorten the freeze

urd keeps the rehearsal's unpacked copy in `/var/lib/forgejo-move/unpack-rehearsal`. In the final
round an `rsync` of only what changed can replace the 11 GB tar and its copy, which would cut the
freeze from about 45 to about 25 minutes. This was not rehearsed; the plain copy above is already
short. From chungus2, with the agent forwarded so that urd reaches `root@` on the old host:

```sh
ssh -A kim@54.39.100.138 'set -euo pipefail
cd /var/lib/forgejo-move
test -d unpack-final || mv unpack-rehearsal unpack-final
S=root@git.taucetiproject.org:/var/lib/forgejo
rsync -a --delete $S/repositories/ unpack-final/repos/
rsync -a --checksum --delete --exclude="/forgejo.db*" --exclude=/indexers --exclude=/repo-archive \
  --exclude=/tmp --exclude=/queues $S/data/ unpack-final/data/
rsync -a --checksum --delete $S/custom/ unpack-final/custom/
rm -f unpack-final/app.ini && cp unpack-final/custom/conf/app.ini unpack-final/app.ini'
```

Run it once before the freeze, while live still runs, to move the bulk, and again right after the
old Forgejo stops (section 5, step 3); the second pass copies only the changes. `data/` and `custom/` are small and compared by
checksum; the repositories are compared by size and time, which is safe for git's
content-named objects, and section 2's server-side ref comparison and fsck catch any ref file the
quick check skipped. In the final round
the dump script is then needed only for the database, counts and refs: run it as above with
`-E TAR=no` added, which skips the tar. Section 2 then starts from `unpack-final` and skips the
unpacking.

## 2. Restore on urd

On urd. The same steps serve the final restore with `ROUND=final`. First unpack and check
everything while the current install is untouched; the block stops at the first failure. The root
disk has room for the archive, the unpacked copy and the installed copy (about 35 GB together).
After pre-seeding (section 1) there is no archive and `unpack-final` is already in place:

```sh
set -euo pipefail
ROUND=rehearsal
cd /var/lib/forgejo-move
sha256sum -c SHA256SUMS-$ROUND
if grep -q " forgejo-dump-$ROUND.tar.zst\$" SHA256SUMS-$ROUND; then
  rm -rf unpack-$ROUND && mkdir -m 700 unpack-$ROUND
  tar --zstd -xf forgejo-dump-$ROUND.tar.zst -C unpack-$ROUND
fi
test "$(sqlite3 forgejo-$ROUND.sqlite 'PRAGMA integrity_check;')" = ok
for f in secret_key internal_token oauth2_jwt_secret; do test -s unpack-$ROUND/custom/conf/$f; done
test -d unpack-$ROUND/repos/taucetiproject/tauceti.git
```

Since the rehearsal `/etc/forgejo/app.ini` on urd is a rehearsal version that keeps the copy
inert if anyone starts it: all cron tasks, mirrors (`[mirror] ENABLED = false`,
`cron.update_mirrors`), the update checker and the external user sync are off, and webhooks and
migrations may only reach `rehearsal.invalid`. It is also kept as
`/etc/forgejo/app.ini.rehearsal`; the production settings are in
`/etc/forgejo/app.ini.pre-rehearsal`, which goes back in place at cutover (section 5, step 6). For
extra isolation while a copy runs, `sudo systemctl set-property --runtime forgejo.service
IPAddressDeny=any IPAddressAllow=localhost` blocks all but local traffic; remove it afterwards with
`sudo systemctl revert forgejo.service`.

Compare live's settings with urd's production settings without showing secrets, and carry over
anything urd lacks (sections and keys, not the secret lines) into `app.ini.pre-rehearsal`:

```sh
grep -vE '^\s*(SECRET_KEY|INTERNAL_TOKEN|JWT_SECRET|LFS_JWT_SECRET|PASSWD)\s*=' unpack-$ROUND/app.ini | diff - <(sudo cat /etc/forgejo/app.ini.pre-rehearsal) || :
```

(Differences are expected here; the `|| :` keeps the `set -e` shell from the block above, whose
`ROUND` and directory the next block uses.)

Then replace the install. This keeps `custom/templates/home.tmpl` (in the dump it is a dangling
link into `/nix/store`; urd has fro-infra's file) and `/etc/forgejo/app.ini`, and takes live's
secrets. Forgejo 17 keeps its git hooks centrally under `data/home` and writes them at start, so no
per-repository hook needs rewriting. The repositories are readable only by `git`, so the loops over
them run as `git`, and both ref lists sort with `LC_ALL=C` so they compare byte for byte. The
database copy comes out in rollback-journal mode; live uses WAL, so it is switched back:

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
test "$(sudo -u git sqlite3 /var/lib/forgejo/data/forgejo.db 'PRAGMA journal_mode=WAL;')" = wal
sudo -u git env LC_ALL=C bash -c 'set -euo pipefail; cd /var/lib/forgejo/repositories; for r in */*.git; do
  echo "== $r"
  git -C "$r" for-each-ref --format="%(objectname) %(refname)" | sort
done' > refs-$ROUND-urd.txt
diff refs-$ROUND.txt refs-$ROUND-urd.txt
sudo -u git env LC_ALL=C bash -c 'set -euo pipefail; cd /var/lib/forgejo/repositories; for r in */*.git; do
  echo "== $r"; git -C "$r" fsck --connectivity-only --no-progress
done'
echo refs-equal fsck-ok
```

Each command stops the `set -e` shell on failure: the ref lists must be equal (they come from the
same files) and `fsck` must succeed on every repository. In the rehearsal fsck took 203 s, most of
the restore's five minutes.

`fsck` also reports "object file is empty" for six loose objects in TauCetiProject/TauCeti, under
`objects/64/5135…`, `63/592f…`, `50/e76d…`, `2a/0049…`, `93/496f…` and `f4/4374…` (the rehearsal
counted five and missed `f4/4374…`; the final round on 18 Dec found all six). They are 0 bytes, dated
18 Nov 2026 12:12 UTC (around the 18 Nov restore), present on live too, and unreachable: fsck
reports no broken links and `forgejo_restore.py check` no broken refs. Left in place they may make
urd's weekly `git_gc_repos` fail. In the final round delete them before starting Forgejo; nothing
reachable changes. The block lists every empty loose object and deletes only if there are exactly
six, with these prefixes, all modified on 18 Nov 2026 between 12:00 and 12:30 UTC:

```sh
O=/var/lib/forgejo/repositories/taucetiproject/tauceti.git/objects
sudo -u git env TZ=UTC find $O -path "$O/[0-9a-f][0-9a-f]/*" -type f -empty -printf '%TY-%Tm-%TdT%TH:%TM %P\n' \
  | LC_ALL=C sort -k2 > empty-objects-$ROUND.txt
cat empty-objects-$ROUND.txt
if [ "$(awk '$1 >= "2026-11-18T12:00" && $1 <= "2026-11-18T12:30" {print substr($2, 1, 7)}' empty-objects-$ROUND.txt | tr '\n' ' ')" \
     = "2a/0049 50/e76d 63/592f 64/5135 93/496f f4/4374 " ] && [ "$(wc -l < empty-objects-$ROUND.txt)" -eq 6 ]; then
  awk -v O=$O '{print O "/" $2}' empty-objects-$ROUND.txt | sudo -u git xargs -r rm -v --
else
  echo 'unexpected empty objects: stop and look before deleting anything'
fi
```

Then check the database and start:

```sh
FJ='sudo -u git env HOME=/var/lib/forgejo FORGEJO_WORK_DIR=/var/lib/forgejo FORGEJO_CUSTOM=/var/lib/forgejo/custom /usr/local/bin/forgejo --config /etc/forgejo/app.ini'
(cd / && $FJ doctor check)
sudo systemctl start forgejo nginx
journalctl -u forgejo -n 50 --no-pager
sudo -u git git config -f /var/lib/forgejo/data/home/.gitconfig core.hooksPath
```

`core.hooksPath` must point into `/var/lib/forgejo/data/home/hooks`.

Until the cutover `SSH_CREATE_AUTHORIZED_KEYS_FILE = false` in `/etc/forgejo/app.ini` leaves
`/var/lib/forgejo/.ssh/authorized_keys` absent, so nobody reaches the copy over urd's open port 22;
HTTP stays on 127.0.0.1 (`ss -tlnp`) behind ufw. The live instance has no webhooks or push mirrors
(F15) and urd's mailer is off, so the copy sends nothing out.

## 3. Check it through an SSH tunnel (from chungus2)

The tunnel reaches urd's nginx, so the checks also cover the proxy. Tokens are sent from files in
headers and never appear on a command line. Each check uses a token that can read its endpoint:
`repos/search` returns 403 with `admin-setup-token`, so it uses `operator-token`; only
`admin-setup-token` has `read:admin` for the user count; and the PR listing uses `pulls`, because
`issues?type=pulls` returns 403 with the issue unit off:

```sh
ssh -fN -M -S /tmp/urd-tunnel -o ExitOnForwardFailure=yes -L 13000:127.0.0.1:80 kim@54.39.100.138
U=http://127.0.0.1:13000 L=https://git.taucetiproject.org
auth() { printf 'Authorization: token %s\n' "$(cat ~/.config/tauceti-forgejo/$1)"; }
total() { local h; h=$(curl -fsS -D - -o /dev/null -H @<(auth $1) "$2") || { echo FAILED; return; }
  printf '%s\n' "$h" | tr -d '\r' | awk -F': ' 'tolower($1)=="x-total-count" {print $2}'; }
for B in $L $U; do
  echo "== $B"
  curl -fsS $B/api/v1/version; echo
  echo "repos $(total operator-token "$B/api/v1/repos/search?limit=1")  users $(total admin-setup-token "$B/api/v1/admin/users?limit=1")"
  echo "PRs $(total operator-token "$B/api/v1/repos/TauCetiProject/TauCeti/pulls?state=all&limit=1&stat=false")"
  curl -fsS -H @<(auth operator-token) "$B/api/v1/repos/TauCetiProject/TauCeti" | jq -ec '{open_pr_counter, size}'
  curl -fsS -H @<(auth operator-token) "$B/api/v1/repos/TauCetiProject/TauCeti/pulls?state=all&sort=newest&limit=5&stat=false" | jq -ec '[.[].number]'
  curl -fsS -H @<(auth operator-token) $B/api/v1/user | jq -er .login
  curl -fsS -H @<(auth mirror-reader-token) $B/api/v1/user | jq -er .login
  curl -fsS $B/user/login | grep -o 'oauth2/GitHub' | head -n1
done
```

Expect the same version apart from the suffix, the same repository and user counts, `kim-em` and
`tauceti-mirror-reader` from the two tokens, and `oauth2/GitHub` on the login page. `FAILED`, a
blank count or a `jq` error means a request failed; look at it before going on. In the
rehearsal both sides had 4 repositories and 13 users, and all 13 accounts matched in id, login,
authentication source, admin flag, active and prohibit-login. `main-sync-token` cannot read
`/user` (403 on both sides, a matter of its scope), so `/user` is no check for it; the queue's main
synchronization exercises it after the unfreeze (section 5, step 9).

In the rehearsal, live is ahead by whatever happened after the dump: PRs numbered above urd's
newest were opened later, and PRs closed or reviewed on live after the snapshot differ (open PRs
were 574 on urd against 570 on live ten minutes later). In the final round the old host is
stopped, so run the loop with `$U` only and compare with `counts-final.txt` from the dump
(section 1), which counts the same things as the API: repositories, individual users (not
organizations), TauCetiProject/TauCeti's pull requests, and its highest issue number, which is the
newest PR because the issue unit is off.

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

- **Binary.** The 18 Dec 2026 move used 17.0.2 with fro-infra's two patches, the version the old
  host ran: the signed `forgejo-src-17.0.2.tar.gz`, patched with `fix-model-init-funcs.patch` and
  `pr-list-stat.patch` (fro-infra 4805c0f), built with
  `make TAGS="bindata timetzdata sqlite sqlite_unlock_notify" backend` and the Go version its
  `go.mod` names (1.26.11), installed as `/usr/local/bin/forgejo-17.0.2-tauceti` with the
  `forgejo` link pointing to it and the official `forgejo-17.0.2` beside it for rollback (F19).
  17.0.3 (10 Dec 2026) has security fixes; upgrading to it is a separate decision. For a later
  move, build the same way from the signed source of the chosen version, install it as
  `/usr/local/bin/forgejo-<version>` and move the `forgejo` link to it. A minor version starts on
  an older 17.0.x database without manual steps, but rerun section 3 with the chosen binary on
  the move's rehearsal copy (before it goes public), including a browser GitHub sign-in if
  possible, before the cutover.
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
- **Pre-seeding (optional).** To shorten the freeze, run section 1's `rsync` pre-seeding once
  shortly before the window, while live still runs.
- **Announce** a one-hour window (Zulip and the TauCeti contributors) at least a day ahead, and
  agree a time with Joscha or Sebastian (the fro-infra change) and David (ports).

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
3. **Stop the old Forgejo and dump**: `ssh root@git.taucetiproject.org systemctl stop forgejo`
   (the freeze starts here), then section 1 with `ROUND=final`, uncapped, and the copy to urd
   (with pre-seeding: the second `rsync` pass, and the dump script with `TAR=no`). With Forgejo
   stopped, the tar, the `VACUUM INTO` copy, `refs-final.txt` and `counts-final.txt` are
   consistent; `refs-final.txt` and `counts-final.txt` are the baseline. Then Joscha or Sebastian
   deploy the fro-infra change that keeps it off (section 4). nginx there answers 502 from now on.
4. **Restore** on urd: section 2 with `ROUND=final`: unpack, install, WAL mode, refs equal to
   `refs-final.txt`, fsck, deleting the six empty objects, `doctor check`, start.
5. **Check** through the tunnel: section 3 without the push, `$U` only. The server-side refs must
   equal `refs-final.txt` and the counts must equal `counts-final.txt`. Stop here and use
   section 6 if anything differs.
6. **Open urd**: first put the production settings back, or cron, mirrors and webhooks stay off in
   production: `sudo cp -p /etc/forgejo/app.ini.pre-rehearsal /etc/forgejo/app.ini`, and
   `sudo systemctl revert forgejo.service` if a runtime `IPAddressDeny` is still set (section 2).
   Then set `SSH_CREATE_AUTHORIZED_KEYS_FILE = true` in `/etc/forgejo/app.ini`, run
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

Estimated times, from the rehearsal:

| Step | Estimate | Notes |
|---|---|---|
| 1. Quiet our writers | 10 to 15 min | before Forgejo stops; GitHub work continues |
| 3. Stop the old Forgejo | 1 min | the freeze starts |
| 3. Final dump: tar uncapped, `VACUUM INTO`, refs, counts, sums | 5 to 8 min | 13 min in the rehearsal, capped and under load; with Forgejo stopped the disk is the limit |
| 3. Copy to urd | 2 min | 119 s in the rehearsal |
| 4. Restore | 6 min | about 5 min in the rehearsal, most of it fsck |
| 5. Check through the tunnel | 5 to 10 min | |
| 6. Open urd | 5 min | needs David present |
| 7 and 8. DNS switch and outside checks | 5 to 10 min | TTL 60 s |
| 9. Unfreeze, then watch the first Forgejo batches | 5 min | |

The freeze, from stopping the old Forgejo to the unfreeze, is about 45 minutes, and about an hour
counting step 1; announce a one-hour window. Copying, restoring and checking take about 20 of
those minutes; the rest is coordination (David for the ports, Kim for DNS). Pre-seeding (section
1) would cut the freeze to about 25 minutes.

## 6. Fallback

Before step 6 (nothing can reach urd yet): if the fro-infra change that keeps the old Forgejo off
is already deployed, Joscha or Sebastian revert it and deploy again, which brings the service back;
otherwise start it (`ssh root@git.taucetiproject.org systemctl start forgejo`). Check that it
answers (`curl -fsS https://git.taucetiproject.org/api/v1/version`), then step 9 unfreezes. Nothing on urd has to be kept.

After step 6, urd may have taken writes, and the old host must not take any until they are
reconciled:

1. Fence urd first: `sudo systemctl stop nginx forgejo`, and ask David to close 80 and 443.
2. Take a quiesced copy on urd: a `VACUUM INTO` copy of the database and the ref list of every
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
  Joscha or Sebastian retire it. Before Forgejo there is shut down for good, remove chungus2's line
  from `/root/.ssh/authorized_keys` on `tauceti-git` (added by hand on 18 Dec 2026, outside
  fro-infra).
- The nightly backup of the database, `/etc/forgejo` and `custom/` (F17, decision 427) is
  [services/forgejo-backup](../services/forgejo-backup/README.md): an online `.backup` copy,
  checked with `PRAGMA integrity_check`, encrypted with age and pushed to tauchonki2, with an
  hourly freshness check there and a weekly restore test on chungus2. Its README has the restore
  steps. It holds no repositories: the tauchonki mirror (F16) covers TauCetiProject/TauCeti and its
  forks, but not `tauceti-claims`, whose only other copies are urd's disk and the move dumps.
- Once that backup has passed a restore test, and `tauceti-claims` has a copy off urd, delete the
  dumps: `/var/lib/forgejo/move` on the old host (where the 18 Dec 2026 final dump was made, as
  root; a run of the section 1 script would instead leave its files in `/home/kim/forgejo-move`),
  `/var/lib/forgejo-move` on urd.
- Settings to check on the new host by hand, since `app.ini` does not hold them (both were missing
  after 18 Dec 2026 and set later that day):
  - `receive.autogc false` on TauCetiProject/TauCeti (decision 308, F3):
    `sudo -u git git -C /var/lib/forgejo/repositories/taucetiproject/tauceti.git config receive.autogc false`.
    The dump copies the repository's `config` from the old host, which never had it set; read it
    back after the restore and set it if it is not `false`.
  - The weekly `forgejo-sqlite-analyze.timer` (F1): Forgejo never runs `ANALYZE` itself, so
    without it the query planner statistics go stale. Install the service and timer F1 describes,
    `sudo systemctl daemon-reload && sudo systemctl enable --now forgejo-sqlite-analyze.timer`,
    and run `sudo systemctl start forgejo-sqlite-analyze.service` once to check it.
- Update [production-config.md](production-config.md): F1, F2 and F3 to urd and `/etc/forgejo/app.ini`,
  F19 and F20 to their live state, C12 to the new addresses.
