#!/usr/bin/env bash
# claim.sh — optional, cooperative task de-contention for Tau Ceti agents.
#
# A claim is a custom git ref `refs/tauceti-claims/<key>` in the work repo, pointing at an orphan
# commit whose message is a JSON lease {owner, expires_at, ...}. Acquire/renew/takeover/release are
# all done with ONE atomic GitHub primitive — `git push --force-with-lease=<ref>:[<oid>]`:
#   * expected EMPTY  → create-only (succeeds iff the ref does not exist)
#   * expected <oid>  → succeeds iff the ref still points at <oid> (compare-and-swap)
# (Validated against real GitHub: a second create is rejected "stale info"; a CAS with the wrong
# old-oid is rejected; with the right old-oid it forces. So races have exactly one winner.)
#
# This is [COOP] in the coordination contract: honoring claims only avoids DUPLICATE work. It is
# NOT the safety mechanism — the branch-level `--force-with-lease` in git-safe-push is. A claim can
# expire (TTL) so a dead holder never blocks anyone; takeover of an expired claim is itself a CAS,
# so two reclaimers can't both win.
#
# Usage:
#   claim.sh acquire <key> [ttl_seconds]   # 0 acquired (or renewed mine) · 1 held by another · 2 error
#   claim.sh renew   <key> [ttl_seconds]   # 0 renewed · 1 lost (taken over / gone) · 2 error
#   claim.sh release <key>                 # 0 released (or wasn't mine / already gone)
#   claim.sh holds   <key>                 # 0 I hold it and it's unexpired · 1 otherwise
#   claim.sh read    <key>                 # print the lease JSON (empty if unclaimed)
#   claim.sh list    [--full] [prefix]     # list live claim refs, all or those under prefix/ (--full fetches each lease)
#   claim.sh gc                            # CAS-delete expired claims
#
# Env: CLAIM_REPO (default TauCetiProject/TauCeti), TAUCETI_WORKER_ID (default host-pid),
#      CLAIM_TTL (default 1500), CLAIM_GITDIR_BASE (per-repo scratch parent),
#      CLAIM_GITDIR (explicit scratch object store override), CLAIM_DETAIL (kept in the lease).
set -uo pipefail

if [[ -n "${TAUCETI_SOURCE_BINDING:-}" ]]; then
    exec "${TAUCETI_SOURCE_PYTHON:?native worker interpreter required}" -m tauceti_worker.source_claims "$@"
fi

REPO="${CLAIM_REPO:-${TAUCETI_REPO:-TauCetiProject/TauCeti}}"
URL="https://github.com/$REPO"
WID="${TAUCETI_WORKER_ID:-$(hostname)-$$}"
# Use the fixed claim URL for strict operations even if another process changes origin.
CLAIM_TARGET=origin
if [[ "$WID" =~ ^import-[0-9a-f]{32}$ ]]; then CLAIM_TARGET="$URL"; fi
DEFAULT_TTL="${CLAIM_TTL:-1500}"
GITDIR="${CLAIM_GITDIR:-${CLAIM_GITDIR_BASE:-$HOME/.cache/tauceti-claims}/${REPO//\//__}.git}"
NS="refs/tauceti-claims"
export GIT_AUTHOR_NAME="tauceti-claim" GIT_AUTHOR_EMAIL="claim@tauceti.invalid"
export GIT_COMMITTER_NAME="tauceti-claim" GIT_COMMITTER_EMAIL="claim@tauceti.invalid"

now() { date +%s; }
ref_of() { printf '%s/%s' "$NS" "$1"; }

# A private scratch repo just for building + pushing claim objects (no work-repo checkout needed).
# Workers on one host share it, so one can find it half made, or its config locked by another writer:
# it waits for either, for about 2 s. An origin that is already right needs no write, hence no lock.
# While origin is not $URL this fails, since a lease pushed there would be one no peer sees. A strict
# owner must be able to write the config as well.
ensure_repo() {
    local err=""
    if [[ ! -d "$GITDIR" ]]; then
        mkdir -p "$(dirname "$GITDIR")"
        git init -q --bare "$GITDIR" || [[ "$CLAIM_TARGET" == origin ]] || return 2
    fi
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        origin_is_url && break
        err=$(scratch_config remote.origin.url "$URL" 2>&1) && break
        sleep 0.2
    done
    origin_is_url || { echo "claim: cannot point $GITDIR at $URL: $err" >&2; return 2; }
    if [[ "$CLAIM_TARGET" != origin ]]; then
        g remote set-url origin "$URL" || return 2
        # A configured pushurl disables pushInsteadOf for origin, but not
        # for the literal URL we pass to Git. Require identical resolution.
        local rc
        g config --get-all remote.origin.pushurl >/dev/null 2>&1
        rc=$?
        [[ "$rc" == 1 ]] || return 2
        [[ "$(g remote get-url --all origin)" == "$URL" &&
           "$(g remote get-url --push --all origin)" == "$URL" ]] || return 2
    fi
}

# Name the scratch repo explicitly, including in shells with safe.bareRepository=explicit. Git still
# runs inside it, so a relative remote (an insteadOf rewrite) is resolved from there.
g() { git -C "$GITDIR" --git-dir=. "$@"; }
# --git-dir, not -C: in a half-made scratch repo, -C finds the repository around it, if there is one.
scratch_config() { git --git-dir="$GITDIR" config --local "$@"; }
origin_is_url() { [[ "$(scratch_config --get-all remote.origin.url 2>/dev/null)" == "$URL" ]]; }

empty_tree() { g hash-object -t tree -w /dev/null; }

# remote_oid REF — current oid of REF on origin, or "" if absent. Fails (pipefail) when origin
# cannot be read: an unreachable or refusing GitHub must never read as "nobody holds it".
remote_oid() { g ls-remote "$CLAIM_TARGET" "$1" 2>/dev/null | awk 'NR==1{print $1}'; }

# lease_json OID — the JSON lease stored in the orphan commit OID (fetched on demand).
lease_json() {
    local oid="$1"
    g cat-file -e "$oid" 2>/dev/null || g fetch -q --no-tags "$CLAIM_TARGET" "$2" 2>/dev/null || true
    g cat-file commit "$oid" 2>/dev/null | sed '1,/^$/d'
}

# build_oid JSON — write an orphan commit (empty tree) whose message is JSON; print its oid.
build_oid() { printf '%s' "$1" | g commit-tree "$(empty_tree)"; }

# payload KEY EXPIRES — the lease JSON for a claim I'm taking now. CLAIM_DETAIL, when set, is kept
# in it as `detail`: what exactly the holder does under KEY (a progress report: the report's branch).
payload() {
    local n; n=$(now)
    jq -nc --arg s "tauceti-claim/v1" --arg o "$WID" --arg h "$(hostname)" \
        --argjson pid "$$" --argjson aq "$n" --argjson ex "$2" --arg res "$1" \
        --arg observed "${CLAIM_OBSERVED_OID:-}" --arg detail "${CLAIM_DETAIL:-}" \
        '{schema:$s, owner:$o, host:$h, pid:$pid, acquired_at:$aq, expires_at:$ex,
          resource:$res, observed_branch_oid:($observed | if . == "" then null else . end)}
         + (if $detail == "" then {} else {detail:$detail} end)'
}

# push_cas REF EXPECTED NEWOID — CAS push (EXPECTED="" ⇒ create-only). 0 win, 1 lost/rejected.
push_cas() {
    local out cur js owner exp
    out=$(g push --force-with-lease="$1:$2" "$CLAIM_TARGET" "$3:$1" 2>&1)
    if [[ $? -eq 0 ]]; then return 0; fi
    grep -qiE 'stale info|cannot lock ref.*expected' <<<"$out" && return 1
    # Concurrent creates can be rejected as "reference already exists". Read
    # the actual lease instead of treating every unfamiliar Git error as an
    # outage: a live peer means ordinary contention, so select other work.
    cur=$(remote_oid "$1") || cur=""
    if [[ -n "$cur" ]]; then
        js=$(lease_json "$cur" "$1")
        owner=$(jq -r '.owner | select(type == "string")' <<<"$js" 2>/dev/null)
        exp=$(jq -r '.expires_at // 0' <<<"$js" 2>/dev/null)
        if [[ -n "$owner" && "$owner" != "$WID" && "$exp" =~ ^[0-9]+$ && "$exp" -gt "$(now)" ]]; then
            return 1
        fi
    fi
    echo "claim: unexpected push error on $1: $out" >&2; return 2
}
push_delete() { g push --force-with-lease="$1:$2" "$CLAIM_TARGET" ":$1" >/dev/null 2>&1; }

validate_lease() {
    local key="$1" js="$2"
    if [[ "$WID" =~ ^import-[0-9a-f]{32}$ ]]; then
        jq -se --arg key "$key" 'length == 1 and (.[0] |
            .schema == "tauceti-claim/v1" and .resource == $key and
            (.owner | type == "string" and length > 0) and
            (.expires_at | type == "number" and . > 0 and . < 100000000000 and . == floor))' \
            <<<"$js" >/dev/null 2>&1 || return 2
    fi
    return 0
}

lease_oid() {
    local msg oid
    msg=$(payload "$1" "$2") && [[ -n "$msg" ]] || return 2
    validate_lease "$1" "$msg" || return 2
    oid=$(build_oid "$msg") && [[ -n "$oid" ]] || return 2
    printf '%s' "$oid"
}

cmd_acquire() {
    local key="$1" ttl="${2:-$DEFAULT_TTL}" ref cur js owner exp n
    ref=$(ref_of "$key"); ensure_repo || return 2
    cur=$(remote_oid "$ref") || return 2
    n=$(now) || return 2
    if [[ -n "$cur" ]]; then
        js=$(lease_json "$cur" "$ref") || js=""
        if ! g cat-file -e "$cur" 2>/dev/null; then
            # Unfetchable: a holder that renewed since ls-remote (the ref moved: a live peer), or
            # an unreadable origin (unknown, never "expired").
            local now_oid; now_oid=$(remote_oid "$ref") || return 2
            [[ "$now_oid" != "$cur" && -n "$now_oid" ]] && return 1
            return 2
        fi
        validate_lease "$key" "$js" || return 2
        owner=$(jq -r '.owner // ""' <<<"$js" 2>/dev/null) || return 2
        exp=$(jq -r '.expires_at // 0' <<<"$js" 2>/dev/null) || return 2
        if [[ "$owner" != "$WID" && "$exp" =~ ^[0-9]+$ && "$exp" -gt "$n" ]]; then
            return 1   # someone else holds a live lease
        fi
        # mine (renew) or expired (takeover): CAS against the observed oid
        local oid; oid=$(lease_oid "$key" "$((n+ttl))") || return 2
        push_cas "$ref" "$cur" "$oid"; return $?
    fi
    local oid; oid=$(lease_oid "$key" "$((n+ttl))") || return 2
    push_cas "$ref" "" "$oid"   # create-only
}

cmd_renew() {
    local key="$1" ttl="${2:-$DEFAULT_TTL}" ref cur js owner n
    ref=$(ref_of "$key"); n=$(now); ensure_repo || return 2
    cur=$(remote_oid "$ref") || return 2   # unreadable is not lost: the heartbeat retries
    [[ -z "$cur" ]] && return 1
    js=$(lease_json "$cur" "$ref") || return 2
    validate_lease "$key" "$js" || return 2
    owner=$(jq -r '.owner // ""' <<<"$js" 2>/dev/null) || return 2
    [[ "$owner" == "$WID" ]] || return 1   # lost / taken over
    if [[ "$WID" =~ ^import-[0-9a-f]{32}$ ]]; then
        local exp
        exp=$(jq -er '.expires_at' <<<"$js") || return 2
        n=$(now) || return 2
        [[ "$exp" -gt "$n" ]] || return 1
    fi
    local oid; oid=$(lease_oid "$key" "$((n+ttl))") || return 2
    push_cas "$ref" "$cur" "$oid"
}

cmd_release() {
    local key="$1" ref cur js owner
    ref=$(ref_of "$key"); ensure_repo || return 2
    cur=$(remote_oid "$ref"); [[ -z "$cur" ]] && return 0
    js=$(lease_json "$cur" "$ref") || return 2
    validate_lease "$key" "$js" || return 2
    owner=$(jq -r '.owner // ""' <<<"$js" 2>/dev/null) || return 2
    [[ "$owner" == "$WID" ]] || return 0   # not mine — leave it
    push_delete "$ref" "$cur"; return 0
}

cmd_holds() {
    local key="$1" ref cur js owner exp n
    ref=$(ref_of "$key"); ensure_repo || return 1
    cur=$(remote_oid "$ref") && [[ -n "$cur" ]] || return 1
    js=$(lease_json "$cur" "$ref") || return 1
    validate_lease "$key" "$js" || return 1
    owner=$(jq -r '.owner // ""' <<<"$js" 2>/dev/null) || return 1
    exp=$(jq -r '.expires_at // 0' <<<"$js" 2>/dev/null) || return 1
    n=$(now) || return 1
    [[ "$owner" == "$WID" && "$exp" =~ ^[0-9]+$ && "$exp" -gt "$n" ]]
}

cmd_read() {
    local ref cur; ref=$(ref_of "$1"); ensure_repo
    cur=$(remote_oid "$ref"); [[ -z "$cur" ]] && return 0
    lease_json "$cur" "$ref"
}

cmd_list() {
    local full="" under=""
    if [[ "${1:-}" == "--full" ]]; then full=1; shift; fi
    if [[ -n "${1:-}" ]]; then
        if [[ "$1" == *..* || "$1" == /* || "$1" == refs/* || "$1" == */ || ! "$1" =~ ^[A-Za-z0-9._/-]+$ ]]; then
            echo "claim: '$1' is not a claim key prefix — refusing" >&2
            exit 2
        fi
        under="$1/"
    fi
    ensure_repo || return 2
    g ls-remote origin "$NS/$under*" 2>/dev/null | while read -r oid ref; do
        local key="${ref#"$NS"/}"
        if [[ -n "$full" ]]; then
            printf '%s\t%s\n' "$key" "$(lease_json "$oid" "$ref" | tr -d '\n')"
        else
            printf '%s\t%s\n' "$key" "$oid"
        fi
    done
}

cmd_gc() {
    local n; n=$(now); ensure_repo
    g ls-remote origin "$NS/*" 2>/dev/null | while read -r oid ref; do
        local js exp; js=$(lease_json "$oid" "$ref"); exp=$(jq -r '.expires_at // 0' <<<"$js" 2>/dev/null)
        if [[ "$exp" =~ ^[0-9]+$ && "$exp" -le "$n" ]]; then
            push_delete "$ref" "$oid" && echo "gc: deleted expired $ref" >&2
        fi
    done
}

cmd="${1:-}"; shift || true
case "$cmd" in
    acquire) cmd_acquire "$@";;
    renew)   cmd_renew "$@";;
    release) cmd_release "$@";;
    holds)   cmd_holds "$@";;
    read)    cmd_read "$@";;
    list)    cmd_list "$@";;
    gc)      cmd_gc "$@";;
    *) echo "usage: claim.sh {acquire|renew|release|holds|read|list|gc} <key> [ttl]" >&2; exit 64;;
esac
