"""Audit rounds: one goal section audited per round, published as an assessment pull request.

docs/audit-queue.md#audit-rounds has the steps, when a round is eligible and why a round takes one
entry. In short: refresh the roadmap clone, the lists snapshot, the content checkout and the credit
store; count the audits left today; fetch the statements export; build the queue (audit_queue)
from those inputs and the source's pull requests; take the first entry that can be audited now
(`skip_reason`, then `_reserve`: its area's lease and one of the account's audits of the day); run
the Progress repository's audit command (material, plan, facts, prompt), the model, `check` (one
retry with the refusal) and `apply`; commit the record(s) on `assess/<R7>/<Area>`, push and open the
pull request through the roadmap repository's publisher.

    audit_due(cfg, counters)         the survey's cheap verdict, never raising
    do_audit(w, sv, c, opts, bubble) the round
    landings(source, sections, ...)  landing rows: the listing and every verified landing kept
    tool_argv / material_argv        the command lines the round runs
    skip_reason(entry, ctx, now)     why an entry cannot be audited now, or None
    resume(w, roadmap, clone, ...)   publish an assessment an earlier round could not, with no model run
    GitHubRoadmap                    where assessment pull requests are opened

The roadmap repository, its open assessments and the leases are GitHub's for every worker, also
in a round bound to a Forgejo source: those steps run inside `_on_github`.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import audit_queue as aq
from .config import Die, NoProgress, SourceUnavailable, audit_goals, audits_enabled, audits_per_day, log
from .constants import AUDIT_ATTEMPT_KEY, AUDIT_ERROR_KEY, CLAIM_TTL_S, ROADMAP

QUEUE_LIMIT = 10
MAX_ENRICHED = 40  # pr_view reads per round, of which older landings may claim half: see `landings`
HISTORY_PAGES = 20  # pages of closed pull requests a round reads of each source for older landings
HISTORY_SETTLE_S = 600  # rows updated this recently are read again next round
REREAD_S = aq.DAY_S  # a kept landing the listing no longer shows is read again at most this often
MAX_AUDIT_ERRORS = 3
ERROR_BACKOFF_S = 6 * 3600
GIVE_UP_S = aq.DAY_S
UNREADABLE_S = 3600  # how long an entry waits after a marker it cites could not be read
NOT_ASSESSED_HOLD_S = 14 * aq.DAY_S  # how long a not-assessed answer stands for an unchanged question
MAX_CONTEXT = 20  # as many pull requests as Progress reads for context
PENDING_S = aq.DAY_S  # how long an unpublished assessment is retried
RENEW_S = CLAIM_TTL_S / 3
FORK_WAITS = (2, 4, 8, 16, 30)  # seconds between looks for a fork GitHub is still creating
KEEP_ROUNDS = 10  # round directories kept for diagnosis
CLAIM_PREFIX = "audit-area"
SLOT_PREFIX = "audit-slot"  # <prefix>/<login>/<Area>: an audit of the account's day, under way or unpublished
BUDGET_PREFIX = "audit-budget"  # <prefix>/<login>: held while a round counts the account's audits and takes one
BUDGET_WAITS = (2, 4, 8, 16, 30)  # seconds between tries for it while another worker counts
TOOL_ENV = "TAUCETI_AUDIT_TOOL"
MATERIAL_SCRIPT = ".github/scripts/gen_goals.py"
EVIDENCE_SCHEMA = "tauceti-audit-evidence/v1"
ROADMAP_BASE = "main"
ANSWER = "answer.md"
EX_GENERATION_CHANGED = 76
EX_UNAVAILABLE = 77  # a file the documentation site should serve cannot be read now
_BRANCH = re.compile(r"assess/([0-9a-f]{7})/([A-Za-z0-9]+)")
_ANY_ASSESSMENT = re.compile(r"assess/[^/]+/([A-Za-z0-9]+)")
_RECORDS_PATH = re.compile(r"(?:TauCetiRoadmap|Completed)/([A-Za-z0-9]+)/ASSESSMENTS\.md")
CONTENT_REF = "origin/docgen"
OPEN_LIST_LIMIT = 1000
_SECTION_KEY = re.compile(r"[A-Za-z0-9]+\.[A-Za-z0-9._-]+")
_CLAIM_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

ANSWER_NOTE = """

## Where to write the answer

Write your answer, exactly as asked above, to the file `{path}`, and nothing else: create or change
no other file and run nothing that changes anything. That file is read as your whole reply.
"""

REFUSAL_NOTE = """

## Your previous answer was refused

The checker refused the answer in `{path}`:

-----BEGIN REFUSAL-----
{reason}
-----END REFUSAL-----

Write a corrected answer to the same file, replacing what is there.
"""


class GiveUp(Exception):
    """The audit command, or the round, refuses this entry; rounds pass it over for `hold` seconds."""

    def __init__(self, why: str, hold: int = GIVE_UP_S):
        super().__init__(why)
        self.hold = hold


class Contended(Exception):
    """Another writer reached the area's assessment branch or pull request first; nothing of this
    round's is published and the entry stays in the queue."""


# --- command lines ---------------------------------------------------------------------------------


def tool_argv(state: Path, *args: str) -> list[str]:
    """`tauceti-progress audit ARGS` from the pinned Progress build (survey.progress_argv), or with
    TAUCETI_AUDIT_TOOL set, that command line in place of `tauceti-progress`."""
    override = os.environ.get(TOOL_ENV, "").strip()
    if override:
        return [*shlex.split(override), "audit", *args]
    from .survey import progress_argv

    return progress_argv(state, "audit", *args)


def run_tool(cfg, *args: str) -> subprocess.CompletedProcess:
    """`tool_argv(cfg.state, *args)` with the facts cache set; a command that cannot start is exit 127."""
    log(f"  $ tauceti-progress audit {args[0]} …")
    try:
        return subprocess.run(
            tool_argv(cfg.state, *args),
            capture_output=True,
            text=True,
            errors="replace",
            env={
                **os.environ,
                "TAUCETI_FACTS_CACHE": os.environ.get("TAUCETI_FACTS_CACHE")
                or str(Path(cfg.state) / "progress/facts-cache"),
            },
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(args, 127, "", f"{type(exc).__name__}: {exc}")


def material_argv(key: str) -> list[str]:
    """The roadmap repository's section material for `key`, run in a roadmap checkout. The script needs
    Python 3.11, which this process has and a host's `python3` may not."""
    return [sys.executable, MATERIAL_SCRIPT, "--material", key]


def content_ref(checkout: Path) -> str:
    """The branch `audit plan` requires the documented commit on: `origin/docgen` where the checkout's
    remote has it (GitHub), else the mainline (a Forgejo content repository has no such branch)."""
    from .targets import content_base

    found = subprocess.run(
        ["git", "-C", str(checkout), "rev-parse", "--verify", "--quiet", f"{CONTENT_REF}^{{commit}}"],
        capture_output=True,
    )
    return CONTENT_REF if found.returncode == 0 else f"origin/{content_base()}"


# --- state -----------------------------------------------------------------------------------------


def audit_dir(cfg) -> Path:
    return Path(cfg.state) / "audit"


def clone_dir(cfg) -> Path:
    """The roadmap clone audit rounds write to: records are applied and branches committed here."""
    return audit_dir(cfg) / "roadmap"


def local_branches(clone: Path) -> list[str]:
    result = subprocess.run(
        ["git", "-C", str(clone), "for-each-ref", "--format=%(refname:short)", "refs/heads/assess/"],
        capture_output=True,
        text=True,
    )
    return result.stdout.split() if result.returncode == 0 else []


def records(clone: Path, without: str | None = None) -> list[dict]:
    """Every assessment record of the clone's checked-out tree and of its local `assess/*` branches,
    the branch `without` left out."""
    out = aq.read_assessments(clone)
    for branch in local_branches(clone):
        if branch != without:
            out += aq.assessment_records_at(clone, branch)
    return out


def _cached_login() -> str | None:
    """The GitHub login when it is already known in this process, without asking the forge."""
    from .github import _github_me

    if _github_me.cache_info().currsize:
        return _github_me()
    return None


def _evidence_digest(entry: dict) -> str:
    return hashlib.sha256(json.dumps(entry.get("evidence", []), sort_keys=True).encode()).hexdigest()


def _given_up_file(cfg) -> Path:
    return audit_dir(cfg) / "given-up.json"


def given_up(cfg) -> dict:
    try:
        value = json.loads(_given_up_file(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def record_give_up(cfg, entry: dict, why: str, now: float, hold: int = GIVE_UP_S) -> None:
    """Pass `entry` over until `hold` seconds from `now`, while its fingerprint and evidence stay the same."""
    value = {k: v for k, v in given_up(cfg).items() if isinstance(v, dict) and v.get("until", 0) > now}
    value[entry["key"]] = {
        "fp": entry["fp"],
        "evidence": _evidence_digest(entry),
        "until": int(now + hold),
        "why": why[:500],
    }
    _write_json(_given_up_file(cfg), value)


# --- the survey's verdict --------------------------------------------------------------------------


def audit_due(cfg, counters) -> tuple[bool, str]:
    """Whether an audit round may run: `(due, reason)`. Reads local state only and never raises."""
    try:
        if not audits_enabled():
            return False, "audit rounds are off (audits = true in workers.toml, --audits or TAUCETI_AUDITS=1)"
        limit = audits_per_day()
        if limit == 0:
            return False, "the daily audit budget is 0 (TAUCETI_AUDITS_PER_DAY)"
        now = time.time()
        last, errors = counters.read(AUDIT_ATTEMPT_KEY), counters.read(AUDIT_ERROR_KEY)
        if errors >= MAX_AUDIT_ERRORS and now - last < ERROR_BACKOFF_S:
            return (
                False,
                f"the last {errors} audit rounds failed; the next waits until {_clock(last + ERROR_BACKOFF_S)}",
            )
        gap = aq.DAY_S // limit
        if last and now - last < gap:
            return (
                False,
                f"an audit round started {int(now - last) // 60} min ago; {limit} a day are one per {gap // 60} min",
            )
        clone, login = clone_dir(cfg), _cached_login()
        if login and (clone / ".git").is_dir():
            if aq.audits_remaining(limit, records(clone), login, now) == 0:
                return False, f"no audits left today ({limit} a day)"
        return True, f"section audit ({limit} a day)"
    except Exception as error:  # noqa: BLE001 - a stage that raises would abort the whole survey
        return False, f"audit due-check failed: {type(error).__name__}: {error}"


def _clock(at: float) -> str:
    return time.strftime("%H:%M UTC", time.gmtime(at))


# --- choosing an entry -----------------------------------------------------------------------------


@dataclass
class Context:
    """What `skip_reason` judges an entry by. `credits` maps a credit record's commit to its pair and
    record; `open_areas` maps a roadmap area to the open assessment pull requests for it, from any
    account (`GitHubRoadmap.open_assessments`); `unpublished` holds the areas this worker has an
    unpublished assessment for; `undocumented` holds the marker refs and credits that are newer than
    the documented library (`undocumented_evidence`); `landed` and `unanswered` are
    `section_landings` and `unanswered_assessments`, and `positions` places library commits."""

    login: str
    credits: dict = field(default_factory=dict)
    area_of: dict = field(default_factory=dict)
    open_areas: dict = field(default_factory=dict)
    unpublished: set = field(default_factory=set)
    given_up: dict = field(default_factory=dict)
    undocumented: dict = field(default_factory=dict)
    landed: dict = field(default_factory=dict)
    unanswered: dict = field(default_factory=dict)
    positions: dict = field(default_factory=dict)
    credits_unverifiable: str = ""


def credit_index(ledger: dict) -> dict:
    return {record.oid: (pair, record) for pair, chain in ledger.items() for record in chain.records}


def skip_reason(entry: dict, ctx: Context, now: float) -> str | None:
    """Why `entry` cannot be audited this round, or None. Cheap: reads nothing."""
    evidence = entry.get("evidence") or []
    if not evidence:
        if entry.get("chains"):
            return f"only unreadable credit chains ({len(entry['chains'])}), no evidence an assessment can cite"
        return "no evidence an assessment can cite"
    if len(evidence) > aq.MAX_EVIDENCE:
        return f"{len(evidence)} pieces of evidence; one assessment lists at most {aq.MAX_EVIDENCE}"
    kinds = {e["kind"] for e in evidence}
    if "credit" in kinds and ctx.credits_unverifiable:
        return ctx.credits_unverifiable
    for e in evidence:
        if e["kind"] != "credit":
            continue
        if e["ref"] not in ctx.credits:
            return f"credit {e['ref'][:12]} is not in the claims clone"
        if e["ref"] in ctx.undocumented:
            return f"credit {e['ref'][:12]} is newer than the documented library"
    for e in evidence:
        if e["kind"] == "marker" and e["ref"] in ctx.undocumented:
            return f"marker {e['ref']} landed after the documented library"
    area = ctx.area_of.get(entry["key"])
    if area in ctx.open_areas:
        return f"an assessment pull request for {area} is open (#{ctx.open_areas[area][0]['number']})"
    if area in ctx.unpublished:
        return f"this worker's last audit of {area} is not published yet"
    held = ctx.given_up.get(entry["key"])
    if (
        isinstance(held, dict)
        and held.get("until", 0) > now
        and held.get("fp") == entry["fp"]
        and held.get("evidence") == _evidence_digest(entry)
    ):
        return f"given up until {_clock(held['until'])}: {held.get('why', '')}"
    return _still_unanswered(entry, ctx, now)


def _refs(evidence) -> frozenset:
    return frozenset((e.get("kind"), str(e.get("ref"))) for e in evidence if isinstance(e, dict))


def _still_unanswered(entry: dict, ctx: Context, now: float) -> str | None:
    """Why asking about `entry` again would repeat a question recently answered not-assessed, or None:
    this evidence was judged so, and no marker for the section landed after the revisions judged at."""
    since = now - NOT_ASSESSED_HOLD_S
    recent = [r for r in ctx.unanswered.get(entry["key"], ()) if (aq._epoch(r.get("at")) or 0) > since]
    same = [r for r in recent if _refs(r["evidence"]) == _refs(entry["evidence"])]
    if not same:
        return None
    judged = max((ctx.positions.get(r["revision"], 0) for r in recent), default=0)
    if judged and any(at is not None and at > judged for _, at in ctx.landed.get(entry["key"], ())):
        return None
    until = time.strftime("%Y-%m-%d", time.gmtime(aq._epoch(same[-1]["at"]) + NOT_ASSESSED_HOLD_S))
    return f"answered not-assessed on this evidence; asked again after {until}, or once more lands for it"


def unanswered_assessments(sections, recorded) -> dict[str, list[dict]]:
    """`{key: records}`, oldest first: the not-assessed assessments of each section at its current text
    that no other verdict follows. All of them count, since workers that see different landings ask
    about different evidence in turn."""
    out = {}
    for section in sections:
        run = []
        for record in aq.at_current_text(section, recorded):
            run = [*run, record] if record.get("verdict") == "not-assessed" else []
        if run:
            out[section.key] = run
    return out


def section_landings(sections, rows, base: str, positions: dict, undocumented: dict, documented: str | None) -> dict:
    """`{key: [(ref, position)]}`: the verified landings whose marker names each section, partial ones
    included, without those newer than the documented library; newest first, those of unknown position
    last. Without a documented library no position is known."""
    known = positions if documented in positions else {}
    out = {}
    for section in sections:
        found = {ref: known.get(at) for ref, at in aq.landed_markers(section, rows, base) if ref not in undocumented}
        out[section.key] = sorted(found.items(), key=lambda row: (-(row[1] or 0), row[0]))
    return out


def undocumented_evidence(rows, ledger: dict, positions: dict, documented: str | None) -> dict:
    """`{ref: commit}` for the landed markers and credits whose commit comes after `documented`, the
    commit the audit reads the library at: an audit now would judge them without their declarations."""
    limit = positions.get(documented)
    if limit is None:
        return {}
    found = {aq.marker_ref(aq.landing_source(row), row["number"]): row.get("revision") for row in rows}
    found |= {oid: record.data.get("revision") for oid, (_, record) in credit_index(ledger).items() if record.data}
    return {ref: at for ref, at in found.items() if ref and isinstance(at, str) and positions.get(at, limit) > limit}


def _own_evidence(entry: dict, ctx: Context) -> bool:
    from .credits import same_account

    for e in entry.get("evidence") or []:
        found = ctx.credits.get(e["ref"]) if e["kind"] == "credit" else None
        author = found[1].data.get("author") if found else None
        if isinstance(author, str) and same_account(author, ctx.login):
            return True
    return False


def prefer_independent(entries: list[dict], ctx: Context) -> list[dict]:
    """Queue order, except that within one reason the entries citing a credit this account wrote come
    after the others. Marker authors are not known here and do not count."""
    first: dict[str, int] = {}
    for n, entry in enumerate(entries):
        first.setdefault(entry["reason"], n)
    return sorted(entries, key=lambda e: (first[e["reason"]], _own_evidence(e, ctx)))


SKIPS_SHOWN = 5


def _summary(skipped: list[tuple[str, str]]) -> str:
    shown = "; ".join(f"{key} ({why})" for key, why in skipped[:SKIPS_SHOWN])
    more = len(skipped) - SKIPS_SHOWN
    return shown + (f"; and {more} more" if more > 0 else "")


# --- inputs ----------------------------------------------------------------------------------------


def refresh_clone(path: Path, url: str) -> bool:
    """A writable clone of the roadmap repository at origin/main with a clean tree. Local `assess/*`
    branches are kept (they count toward the day's audits) until they are two days old."""
    from .agents import discard_checkout

    def git(*args):
        return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True)

    if path.exists() and not (path / ".git").is_dir() and not discard_checkout(path, "no git metadata"):
        return False
    if (path / ".git").is_dir():
        if git("fetch", "-q", "origin").returncode:
            return False
        if git("checkout", "-q", "-f", "-B", ROADMAP_BASE, f"origin/{ROADMAP_BASE}").returncode:
            if not discard_checkout(path, "forced checkout of the roadmap clone failed"):
                return False
        else:
            git("clean", "-fdxq")
            old = time.time() - 2 * aq.DAY_S
            for line in git(
                "for-each-ref", "--format=%(committerdate:unix) %(refname:short)", "refs/heads/assess/"
            ).stdout.splitlines():
                when, _, branch = line.partition(" ")
                if when.isdigit() and int(when) < old:
                    git("branch", "-q", "-D", branch)
            return True
    path.parent.mkdir(parents=True, exist_ok=True)
    return subprocess.run(["git", "clone", "-q", url, str(path)]).returncode == 0


def _landings_file(cfg) -> Path:
    return audit_dir(cfg) / "landings.json"


def _source_key(source) -> str:
    repository = getattr(source, "repository", None)
    return str(getattr(repository, "key", None) or getattr(source, "repo", None) or type(source).__name__)


def _read_json(path: Path | None) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8")) if path else {}
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, path)


_MARKER_FIELDS = ("focus", "id", "fp", "fp_rule", "roadmap_sha", "partial")
_VIEW_FIELDS = ["number", "state", "baseRefName", "title", "body", "url", "author", "mergedAt", "mergeCommit"]


def cited_markers(assessments, sections) -> set[str]:
    """The marker refs the assessments of `sections` cite: numbers of the content repository and
    qualified keys of pull requests elsewhere (`audit_queue.marker_ref`)."""
    keys = {(s.area, s.key) for s in sections}
    return {
        str(e["ref"])
        for r in assessments
        if (r["section"].get("focus"), r["section"].get("id")) in keys
        for e in r["evidence"]
        if isinstance(e, dict) and e.get("kind") == "marker" and isinstance(e.get("ref"), (str, int))
    }


def _kept_row(fact: dict, view: dict | None = None) -> dict | None:
    """What a verified landing keeps of itself: enough to rebuild its landing row with no listing."""
    from .targets import _markers

    markers = [{k: d[k] for k in _MARKER_FIELDS if k in d} for _, d in _markers(fact["body"])]
    if not (fact["verified"] and fact["state"] in ("MERGED", "CLOSED") and markers):
        return None
    markers.sort(key=lambda m: json.dumps(m, sort_keys=True))
    row = {"number": fact["number"], "state": fact["state"], "baseRefName": fact.get("baseRefName"), "markers": markers}
    if fact.get("url"):
        row["url"] = fact["url"]
    author = ((view or {}).get("author") or {}).get("login")
    if isinstance(author, str) and author:
        row["author"] = author
    return row


def _kept_fact(row: dict) -> dict:
    body = "".join(f"<!--tauceti-target:v1 {json.dumps(m, separators=(',', ':'))}-->\n" for m in row["markers"])
    fact = {"number": row["number"], "state": row["state"], "baseRefName": row.get("baseRefName"), "body": body}
    fact["verified"] = True
    if row.get("url"):
        fact["url"] = row["url"]
    return fact


def _read_history(source, saved: dict, keys: set) -> bool:
    """Read on through the source's closed pull requests, least recently updated first, from where the
    last round stopped, at most HISTORY_PAGES pages; whether `saved` changed. `saved["history"]` holds
    each source's cursor, moved only past pages read whole, and `saved["found"]` the (focus, id) pairs
    of each landing whose marker names a section: one of `keys`, or any id in the form of a section
    key, so that a goal added later needs no second pass. A kept landing is noted when its kept
    markers lack one of them, as after a marker corrected out of the listing. A row here is no
    evidence: `landings` reads the pull request itself before it keeps it. `saved["updated"]` holds
    the update time each was noted at: the rows at the cursor come up again every round, and only
    an update since then lets one be asked for before its day is over."""
    from tauceti_tools.forge import ForgeError

    from .github import GitHubError
    from .targets import _markers, content_base

    turn = getattr(source, "closed_prs_after", None)
    if turn is None:
        return False
    name, before = _source_key(source), time.time() - HISTORY_SETTLE_S
    start = cursor = saved["history"].get(name)
    changed, more, pages = False, True, 0
    while more and pages < HISTORY_PAGES:
        try:
            rows, cursor, more = turn(cursor, before=before)
        except (GitHubError, ForgeError, SourceUnavailable) as error:
            log(f"audit: {name}: older landings unreadable ({error}); the next round reads on from there")
            break
        pages += 1
        for row in rows:
            named = sorted({k for k, _ in _markers(row["body"]) if k in keys or _SECTION_KEY.fullmatch(k[1])})
            if not named or row.get("baseRefName", content_base()) != content_base():
                continue
            k, note = f"{name}#{row['number']}", ([list(pair) for pair in named], row.get("updatedAt"))
            if _keeps(saved["kept"].get(k), named) or (saved["found"].get(k), saved["updated"].get(k)) == note:
                continue
            (saved["found"][k], saved["updated"][k]), changed = note, True
            saved["tried"].pop(k, None)  # updated since it was last asked for
        saved["history"][name] = cursor
    if pages > 1:
        log(f"audit: {name}: read {pages} page(s) of older pull requests" + ("; more next round" if more else ""))
    return changed or cursor != start


def _names(named, keys: set) -> bool:
    return isinstance(named, list) and any(isinstance(pair, list) and tuple(pair) in keys for pair in named)


def _keeps(row, named) -> bool:
    """Whether the markers of a kept row (None: not kept) name every section of `named`."""
    have = {(m.get("focus"), m.get("id")) for m in (row or {}).get("markers") or []}
    return bool(have) and isinstance(named, list) and all(tuple(pair) in have for pair in named)


def landings(source, sections, memory: Path | None = None, cited=()) -> list[dict]:
    """The source's open and recently merged pull requests as landing rows (audit_queue.landing_facts),
    a queue landing with the commit its proof established, together with every verified landing an
    earlier round kept. The merged listing is cut at MERGED_LIMIT, so each verified landing with a
    marker is kept in `memory` as last observed and rebuilt from there once it leaves the listing.
    Those that left it before any round saw them are found by `_read_history`.

    `memory` is `{"kept": {"<source>#<number>": row}, "resolved": {...: {revision, merged_at?,
    queue?}}, "tried": {...: time}, "seen": {...: time}, "history": {"<source>": cursor}, "found":
    {"<source>#<number>": [[focus, id]]}, "updated": {...: time}}`. Reads by `pr_view` share one
    budget of MAX_ENRICHED a round, the least recently asked first and on a tie in this order:
    rebuilding each pull request of `cited` that is neither listed nor kept, and the merge commit
    and time of a merged row whose marker names one of `sections`. Reads left over re-read kept
    rows the listing no longer shows, cited or naming one of `sections`, neither observed nor asked
    for REREAD_S, the least recently observed or asked first. The landings `found` for one of
    `sections` that are not kept, or not with every section they were found for, get the reads all
    these leave, and half the budget if they leave less, so that neither a backlog of older landings
    nor the other reads can take all of it. The body read then decides, whatever the history said.
    A listed row replaces a kept one for the round; a kept row is dropped
    once its pull request is seen open again, and kept when a later queue proof fails, which cannot
    be told from a failed read. Every row names the repository the source reads (`source`); of
    `cited` (marker refs) the source reads only those that name its own pull requests."""
    from tauceti_tools.forge import ForgeError

    from .github import GitHubError, _parse_iso8601
    from .targets import MERGED_LIMIT, MERGED_SEARCH, _markers, content_base

    rows = source.open_prs()
    if rows is None:
        raise SourceUnavailable("open pull requests are unavailable")
    rows = [*rows, *source.merged_prs(f"{MERGED_SEARCH} base:{content_base()} sort:updated-desc", limit=MERGED_LIMIT)]
    saved = _read_json(memory)
    names = ("kept", "resolved", "tried", "seen", "history", "found", "updated")
    saved = {name: saved.get(name) if isinstance(saved.get(name), dict) else {} for name in names}
    kept, resolved, tried, seen, found, updated = (saved[name] for name in names if name != "history")
    keys = {(s.area, s.key) for s in sections}
    if memory is not None and _read_history(source, saved, keys):
        _write_json(memory, saved)  # before the reads below, whose failure ends the round
    prefix = _source_key(source) + "#"
    origin = aq.source_of(source)
    cited = {n for ref in cited if (n := aq.ref_number(origin or aq.CONTENT_SOURCE, ref)) is not None}

    def key(fact):
        return prefix + str(fact["number"])

    def queued():
        return {
            int(k[len(prefix) :]): v
            for k, v in resolved.items()
            if k.startswith(prefix) and k[len(prefix) :].isdigit() and isinstance(v, dict) and v.get("queue")
        }

    changed, now = False, int(time.time())

    def observe(fact, view=None):
        """Keep a verified landing as observed; forget a kept one seen open again. A kept one seen with
        no marker keeps an empty marker list, which is no evidence and stops an older copy returning;
        a kept one whose queue proof failed is left as it was."""
        nonlocal changed
        k, row = key(fact), _kept_row(fact, view)
        if fact["state"] == "OPEN":
            if k in kept:
                kept.pop(k)
                resolved.pop(k, None)
                seen.pop(k, None)
                changed = True
        elif row is None and k in kept and not any(True for _ in _markers(fact["body"])):
            row = {"number": fact["number"], "state": fact["state"], "baseRefName": fact.get("baseRefName")}
            row["markers"] = []
        if row is None or fact["state"] == "OPEN":
            return
        old = kept.get(k)
        if isinstance(old, dict) and "author" not in row and old.get("author"):
            row["author"] = old["author"]
        if row != old:
            kept[k] = row
        seen[k], changed = now, True
        if fact["state"] == "CLOSED" and fact["verified"] and "revision" in fact and key(fact) not in resolved:
            resolved[key(fact)] = {"revision": fact["revision"], "queue": True}
            if "merged_at" in fact:
                resolved[key(fact)]["merged_at"] = fact["merged_at"]
            changed = True

    def rebuilt(k, row):
        fact, known = _kept_fact(row), resolved.get(k)
        if origin is not None:
            fact["source"] = origin
        if isinstance(known, dict) and isinstance(known.get("revision"), str):
            fact["revision"] = known["revision"]
            if type(known.get("merged_at")) is int:
                fact["merged_at"] = known["merged_at"]
        return fact

    facts = aq.landing_facts(rows, source, known=queued())
    for fact in facts:
        observe(fact)
    listed = {f["number"] for f in facts}
    held = {}
    for k, row in sorted(kept.items()):
        if k.startswith(prefix) and isinstance(row, dict) and type(row.get("number")) is int:
            held[row["number"]] = k
            if row["number"] not in listed and row.get("markers"):
                facts.append(rebuilt(k, row))
    present = {f["number"] for f in facts} | set(held)
    for k in [k for k, named in found.items() if _keeps(kept.get(k), named)]:
        found.pop(k)
        updated.pop(k, None)
        changed = True

    wanted = []
    for fact in facts:
        if fact["state"] != "MERGED" or "revision" in fact:
            continue
        if not any(k in keys for k, _ in _markers(fact["body"])):
            continue
        known = resolved.get(key(fact))
        if isinstance(known, dict) and isinstance(known.get("revision"), str):
            fact["revision"] = known["revision"]
            if type(known.get("merged_at")) is int:
                fact.setdefault("merged_at", known["merged_at"])
            continue
        wanted.append((1, fact))
    missing = set(cited) - present
    wanted += [(0, {"number": n}) for n in sorted(missing)]

    def asked(item):
        at = tried.get(key(item[1]), 0)
        return (at if isinstance(at, (int, float)) else 0, item[0], item[1]["number"])

    older = {int(k[len(prefix) :]) for k, named in found.items() if k.startswith(prefix) and _names(named, keys)}
    waiting = [(2, {"number": n}) for n in older - listed - missing]
    waiting = [item for item in waiting if now - asked(item)[0] >= REREAD_S]  # an unproven one: once a day
    asking = {f["number"] for _, f in wanted}

    def stale(n):
        # A failed read moves `tried` and not `seen`: by the later of the two, a row read this round
        # goes behind every row not read since, so rows that keep failing cannot hold the budget.
        at = [t for t in (seen.get(held[n]), tried.get(held[n])) if isinstance(t, (int, float))]
        return max(at, default=0)

    due = {
        n
        for n, k in held.items()
        if n not in listed
        and n not in asking
        and now - stale(n) >= REREAD_S
        and (n in cited or any(m in keys for m, _ in _markers(_kept_fact(kept[k])["body"])))
    }
    reads = sorted(wanted, key=asked) + [(0, {"number": n}) for n in sorted(due, key=lambda n: (stale(n), n))]
    # In one order, each landing new in the history would go before every read that failed once.
    share = min(len(waiting), max(MAX_ENRICHED // 2, MAX_ENRICHED - len(reads)))
    reads = reads[: MAX_ENRICHED - share]
    reading = {f["number"] for _, f in reads}  # a kept row can be due both ways
    reads += [item for item in sorted(waiting, key=asked) if item[1]["number"] not in reading][:share]
    for rank, fact in reads:
        view = source.pr_view(fact["number"], _VIEW_FIELDS if rank != 1 else ["mergedAt", "mergeCommit"]) or {}
        tried[key(fact)], changed = now, True
        if rank != 1:
            if view.get("number") != fact["number"] or not isinstance(view.get("body"), str):
                continue
            try:
                read = aq.landing_facts([{**view, "state": str(view.get("state", "")).upper()}], source, queued())
            except (GitHubError, ForgeError, SourceUnavailable):
                if rank == 2:  # nothing depends on it yet: it waits its turn again
                    continue
                raise
            if not read:
                continue
            fact = read[0]
            observe(fact, view)
            if fact["verified"] or fact["state"] != "CLOSED" or not any(True for _ in _markers(fact["body"])):
                found.pop(key(fact), None)  # kept as read, open or without a marker: an update brings it back
                updated.pop(key(fact), None)
            row = kept.get(key(fact))
            if isinstance(row, dict) and row.get("markers"):
                fact = rebuilt(key(fact), row)
            facts = [f for f in facts if f["number"] != fact["number"]]
            facts.append(fact)
            if fact["state"] != "MERGED":
                if key(fact) in kept and key(fact) not in found:
                    tried.pop(key(fact), None)
                continue
        commit = (view.get("mergeCommit") or {}).get("oid")
        when = _parse_iso8601(view.get("mergedAt"))
        if when is not None:
            fact.setdefault("merged_at", when)
        if "revision" in fact:
            tried.pop(key(fact), None)
        elif isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit):
            fact["revision"] = commit
            resolved[key(fact)] = {"revision": commit, **({"merged_at": when} if when is not None else {})}
            tried.pop(key(fact), None)
    if memory is not None and changed:
        _write_json(memory, saved)
    return facts


def latest_statements(cfg) -> Path | None:
    """The statements export the newest audit plan kept beside it, if any."""
    found = sorted(
        (audit_dir(cfg) / "rounds").glob("*/plan.json.statements-*.json.gz"), key=lambda p: p.stat().st_mtime
    )
    return found[-1] if found else None


def round_statements(cfg) -> tuple[aq.Statements | None, str]:
    """The statements export declaration validity is checked against, and how it was found: fetched
    this round (`audit statements`), else the newest copy a plan kept, else none. Never raises."""
    proc = run_tool(cfg, "statements")
    if proc.returncode == 0:
        path = _field(proc.stdout, "path")
        if path:
            try:
                found = aq.read_statements(Path(path))
                return found, f"the fetched statements at {found.commit[:12]}"
            except aq.AuditQueueError as error:
                why = str(error)
        else:
            why = "audit statements named no path"
    elif proc.returncode == EX_GENERATION_CHANGED:
        why = "the documentation is redeploying"
    else:
        why = _last_line(proc.stderr) or f"audit statements exited {proc.returncode}"
    kept = latest_statements(cfg)
    if kept is None:
        return None, f"not checked (fetching failed: {why}; no copy a plan kept)"
    try:
        found = aq.read_statements(kept)
    except aq.AuditQueueError as error:
        return None, f"not checked (fetching failed: {why}; the kept copy: {error})"
    return found, f"the statements a plan kept at {found.commit[:12]} (fetching failed: {why})"


def _field(text: str | None, name: str) -> str:
    prefix = f"{name}: "
    return next((line[len(prefix) :].strip() for line in (text or "").splitlines() if line.startswith(prefix)), "")


def round_sources(w) -> list:
    """The sources whose pull requests this round reads: its own, then the worker's other one. A round
    bound to Forgejo reads GitHub's; one on GitHub reads Forgejo's when the worker works there too."""
    from .work_units import _target_reads
    from .worker_sources import enabled, native_source

    if getattr(w.gh, "direct_source", False) is True:
        from .github import GitHub

        return [w.gh, _target_reads(GitHub())]
    return [w.gh, native_source(w.cfg)] if enabled() else [w.gh]


def _marker_view(ref: str, sources) -> dict:
    """The author, title and body of the pull request marker ref `ref` names, from the source it
    belongs to. GiveUp for a short while when it cannot be read: without its author the record would
    say `independent: false`, which the assessments gate refuses once it can read the author itself."""
    from tauceti_tools.forge import ForgeError

    from .github import GitHubError

    for source in sources:
        number = aq.ref_number(aq.source_of(source) or aq.CONTENT_SOURCE, ref)
        if number is not None:
            try:
                view = source.pr_view(number, ["author", "title", "body"])
            except (GitHubError, ForgeError):
                break
            if isinstance(view, dict) and isinstance(view.get("body"), str):
                return view
            break
    raise GiveUp(f"marker {ref} could not be read", hold=UNREADABLE_S)


def evidence_file(entry: dict, ctx: Context, sources) -> dict:
    """The `tauceti-audit-evidence/v1` document for `entry`: each credit with its record, each marker
    with the title, body and author of its pull request (no author for a deleted account). `context`
    names the newest MAX_CONTEXT other landings for the section, which are shown and not judged."""
    out = []
    for e in entry["evidence"]:
        if e["kind"] == "credit":
            out.append({"kind": "credit", "ref": e["ref"], "record": ctx.credits[e["ref"]][1].data})
            continue
        item, view = {"kind": "marker", "ref": e["ref"]}, _marker_view(e["ref"], sources)
        author = (view.get("author") or {}).get("login")
        if isinstance(author, str) and author:
            item["author"] = author
        for name in ("title", "body"):
            if isinstance(view.get(name), str):
                item[name] = view[name]
        out.append(item)
    cited = {e["ref"] for e in entry["evidence"] if e["kind"] == "marker"}
    context = [{"kind": "marker", "ref": ref} for ref, _ in ctx.landed.get(entry["key"], ()) if ref not in cited]
    return {"schema": EVIDENCE_SCHEMA, "evidence": out, "context": context[:MAX_CONTEXT]}


def queue_entry_file(entry: dict) -> dict:
    """`entry` alone as a queue file, without `chains` and `marks`, which the audit command does not take."""
    return aq.queue_file([{k: v for k, v in entry.items() if k not in ("chains", "marks")}])


# --- the roadmap repository ------------------------------------------------------------------------


@contextlib.contextmanager
def _on_github():
    """This worker's GitHub client, credentials and claim namespace, also while the round is bound to a
    Forgejo source, whose `gh`, Git credentials, lease script and commit identity are Forgejo's."""
    from .worker_sources import current, shared_github_environment

    if current() is None:
        yield
        return
    with shared_github_environment():
        for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
            os.environ.pop(name, None)
        yield


class GitHubRoadmap:
    """The roadmap repository, on GitHub as the assessments gate is: who this worker publishes as,
    the open assessment pull requests, and the push and pull request of one assessment branch."""

    def __init__(self, repo: str = ROADMAP, base_url: str = "https://github.com"):
        self.repo, self.base_url = repo, base_url.rstrip("/")

    @property
    def clone_url(self) -> str:
        return f"{self.base_url}/{self.repo}"

    def _gh(self, args: list[str]) -> subprocess.CompletedProcess:
        from .github import GitHub

        return GitHub(self.repo)._gh(args)

    def _pulls(self, *args: str, fields: str) -> list[dict]:
        p = self._gh(["pr", "list", "--repo", self.repo, *args, "--limit", str(OPEN_LIST_LIMIT), "--json", fields])
        if p.returncode:
            raise Die(f"audit: cannot list pull requests in {self.repo}: {(p.stderr or '').strip()[-200:]}")
        rows = json.loads(p.stdout or "[]")
        if len(rows) >= OPEN_LIST_LIMIT:
            # A cut listing could hide an area's open assessment, and a second one would collide with it.
            raise Die(f"audit: {self.repo} has {OPEN_LIST_LIMIT} or more such pull requests; the listing is cut")
        return sorted(rows, key=lambda r: r["number"])

    def login(self) -> str:
        from .github import _github_me

        with _on_github():
            return _github_me()

    def open_assessments(self) -> dict[str, list[dict]]:
        """`{area: [{number, author, created, commit}]}` for the open pull requests from a head branch
        `assess/*/<Area>`, whoever opened them and from whichever fork: one listing of the
        repository's open pull requests."""
        from .github import _parse_iso8601

        with _on_github():
            rows = self._pulls("--state", "open", fields="number,headRefName,headRefOid,author,createdAt")
        out = {}
        for row in rows:
            branch = str(row.get("headRefName") or "")
            if m := _ANY_ASSESSMENT.fullmatch(branch):
                author = (row.get("author") or {}).get("login") or ""
                created = _parse_iso8601(row.get("createdAt"))
                commit = row.get("headRefOid")
                out.setdefault(m.group(1), []).append(
                    {"number": row["number"], "author": author, "created": created, "commit": commit}
                )
        return out

    def find_published(self, branch: str, commit: str) -> str | None:
        """The pull request, open or not, whose head is `commit` on a branch named `branch`, or None."""
        with _on_github():
            rows = self._pulls("--state", "all", "--head", branch, fields="number,url,headRefOid")
        return next((r.get("url") or f"#{r['number']}" for r in rows if r.get("headRefOid") == commit), None)

    def push_repository(self, login: str) -> str:
        """The repository the branch is pushed to: the roadmap repository when this account may push
        there, else this account's fork of it, found by ancestry and made when missing."""
        from .github import can_push
        from .github_forks import ForkUnknown, discover
        from .github_transport import read_context

        if can_push(self.repo) is True:
            return self.repo

        def read(args):
            with read_context(fresh=True, direct=True):
                p = self._gh(args)
            if p.returncode:
                raise ForkUnknown((p.stderr or "").strip()[-200:] or "the fork listing failed")
            return p.stdout

        try:
            found = discover(read, self.repo)
            if found["absent"]:
                self._gh(["repo", "fork", self.repo, "--clone=false"])
                for wait in FORK_WAITS:
                    if (found := discover(read, self.repo))["fork"]:
                        break
                    time.sleep(wait)
        except ForkUnknown as error:
            raise Die(f"audit: cannot find a fork of {self.repo} under {login}: {error}") from None
        if not found["fork"] or found["actor"] != login.lower():
            raise Die(f"audit: no fork of {self.repo} under {login} to push to")
        return found["fork"]

    def _remote_oid(self, url: str, ref: str) -> str:
        """The commit `ref` names in the repository at `url`, or "" when it does not exist."""
        listed = subprocess.run(["git", "ls-remote", url, ref], capture_output=True, text=True)
        if listed.returncode:
            raise Die(f"audit: reading {ref} failed: {listed.stderr.strip()[-300:]}")
        return next((line.split()[0] for line in listed.stdout.splitlines() if line.split()[1:] == [ref]), "")

    def publish(self, clone: Path, branch: str, title: str, body: str, login: str) -> str:
        """Push the clone's HEAD as `branch` and open its pull request; the pull request's URL. The
        caller holds the area's lease. Contended when an assessment pull request for the area is
        open, or the branch moved after it was read here."""
        with _on_github():
            return self._publish(clone, branch, title, body, login)

    def _publish(self, clone: Path, branch: str, title: str, body: str, login: str) -> str:
        area = _BRANCH.fullmatch(branch).group(2)
        target = self.push_repository(login)
        url = f"{self.base_url}/{target}"
        ref = f"refs/heads/{branch}"
        if area in (found := self.open_assessments()):
            raise Contended(f"an assessment pull request for {area} is open (#{found[area][0]['number']})")
        expected = self._remote_oid(url, ref)
        # A branch left by a closed pull request is replaced; one that moved since it was read is
        # another writer's, and an empty expectation makes the push create-only.
        pushed = subprocess.run(
            ["git", "-C", str(clone), "push", "-q", f"--force-with-lease={ref}:{expected}", url, f"HEAD:{ref}"],
            capture_output=True,
            text=True,
        )
        if pushed.returncode:
            if self._remote_oid(url, ref) != expected:
                raise Contended(f"{branch} was written by another publisher")
            raise Die(f"audit: pushing {branch} failed: {pushed.stderr.strip()[-300:]}")
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as f:
            f.write(body)
        try:
            p = self._gh(
                [
                    "pr",
                    "create",
                    "--repo",
                    self.repo,
                    "--base",
                    ROADMAP_BASE,
                    "--head",
                    f"{target.split('/')[0]}:{branch}",
                    "--title",
                    title,
                    "--body-file",
                    f.name,
                ]
            )
        finally:
            Path(f.name).unlink(missing_ok=True)
        if p.returncode:
            raise Die(f"audit: opening the pull request for {branch} failed: {(p.stderr or '').strip()[-300:]}")
        return (p.stdout or "").strip().splitlines()[-1] if (p.stdout or "").strip() else ""


# --- the round -------------------------------------------------------------------------------------


def _claim(owner: str | None = None):
    """A claim under a token of its own, or under `owner`, the token of an earlier round's claim."""
    from .work_units import _ProgressClaim

    claim = _ProgressClaim()
    if owner:
        claim.env["TAUCETI_WORKER_ID"] = owner
    return claim


def do_audit(w, sv, c, opts, bubble, *, roadmap=None) -> int | None:
    if not audits_enabled() or audits_per_day() == 0:
        raise NoProgress("audit: audit rounds are off")
    w.counters.write(AUDIT_ATTEMPT_KEY, int(time.time()))
    try:
        rc = _round(w, opts, roadmap or GitHubRoadmap())
    except NoProgress:
        raise
    except Exception:
        w.counters.incr(AUDIT_ERROR_KEY)
        raise
    w.counters.write(AUDIT_ERROR_KEY, 0)
    return rc


def round_goals(lists: Path) -> list:
    """The goals a round queues sections from: those TAUCETI_AUDIT_GOALS names, or every goal whose
    items file is a work list. A goal that is not assignable yet has no target-list marker."""
    from .audits_cli import _goals
    from .targets import GOAL_DIR, MARKER_RE

    names = audit_goals()
    if names is None:
        found = sorted((lists / GOAL_DIR).glob("*-items.md"))
        ready = [p for p in found if MARKER_RE.search(p.read_text(encoding="utf-8"))]
        if left := [p.name.removesuffix("-items.md") for p in found if p not in ready]:
            log(f"audit: not yet a work list, left out: {', '.join(left)}")
        names = [p.name.removesuffix("-items.md") for p in ready]
        if not names:
            raise NoProgress("audit: no goal's items file is a work list yet")
    return _goals(lists, names, False)


def spent_elsewhere(opened: dict, clone: Path, login: str, now: float) -> int:
    """Open assessment pull requests this account made in the last day at commits no branch of this
    clone is at: its other workers' audits, which no record on the roadmap's main counts yet. Two
    workers' branches for an area at one revision have the same name, so the name does not tell."""
    from .credits import same_account

    held = set(_git(clone, "for-each-ref", "--format=%(objectname)", "refs/heads/assess/").stdout.split())
    return sum(
        same_account(row["author"], login) and (row["created"] or now) > now - aq.DAY_S and row["commit"] not in held
        for rows in opened.values()
        for row in rows
    )


def _round(w, opts, roadmap) -> int | None:
    from tauceti_tools.forge import ForgeError

    from . import credits
    from .agents import fetch_ref, prepare_checkout
    from .github import GitHubError
    from .worker_sources import current

    limit, now = audits_per_day(), time.time()
    login = roadmap.login()
    clone = clone_dir(w.cfg)
    # Listed before the clone is refreshed: an assessment that merges in between is seen twice, not missed.
    opened = roadmap.open_assessments()
    with _on_github():
        refreshed = refresh_clone(clone, roadmap.clone_url)
    if not refreshed:
        raise Die(f"audit: refreshing the roadmap clone {clone} failed")
    if resume(w, roadmap, clone, login, now):
        return 0
    recorded = records(clone)
    remaining = max(0, aq.audits_remaining(limit, recorded, login, now) - spent_elsewhere(opened, clone, login, now))
    if remaining == 0:
        raise NoProgress(f"audit: no audits left today ({limit} a day for {login})")
    lists = Path(w.cfg.state) / "refs" / "roadmap"
    if not fetch_ref(ROADMAP, lists):
        raise Die(f"audit: fetching {ROADMAP} failed")
    if not prepare_checkout(w.cfg, work="audit"):
        raise Die("audit: checkout failed")
    source = current()
    try:
        store = credits.store_for(w.cfg.state, source)
        ledger = store.read()
    except (credits.StoreUnavailable, Die) as error:
        raise Die(f"audit: cannot read the credit store ({error})") from None

    sources = round_sources(w)
    try:
        chosen, _ = aq.sections(round_goals(lists), clone)
        classifications, _ = aq.read_classifications(clone)
        inputs = aq.Inputs(now=now, assessments=aq.read_assessments(clone), classifications=classifications)
        inputs.ledger = ledger
        cited = cited_markers(recorded, chosen)
        try:
            inputs.landings = [f for s in sources for f in landings(s, chosen, _landings_file(w.cfg), cited)]
        except (GitHubError, ForgeError) as error:
            raise SourceUnavailable(f"audit: the pull requests that landed cannot be read ({error})") from None
        inputs.revisions.update(aq.content_positions(w.cfg.checkout))
        statements, validity = round_statements(w.cfg)
        if statements is not None:
            inputs.validity = (aq.StatementsValidity(statements),)
        due = aq.entries(chosen, inputs)
        foreign = aq.left_out(chosen, inputs.landings)
    except aq.AuditQueueError as error:
        raise Die(f"audit: {error}") from None
    documented = statements.commit if statements is not None else None
    undocumented = undocumented_evidence(inputs.landings, ledger, inputs.revisions, documented)
    due_keys = {entry["key"] for entry in due}
    asked = [s for s in chosen if s.key in due_keys]
    ctx = Context(
        login=login,
        credits=credit_index(ledger),
        area_of={s.key: s.area for s in chosen},
        open_areas=opened,
        unpublished={path.stem for path in _pending_dir(w.cfg).glob("*.json")},
        given_up=given_up(w.cfg),
        undocumented=undocumented,
        landed=section_landings(asked, inputs.landings, inputs.base, inputs.revisions, undocumented, documented),
        unanswered=unanswered_assessments(asked, recorded),
        positions=inputs.revisions,
    )
    if credits.credit_forge() == "forgejo":
        ctx.credits_unverifiable = "the assessments gate reads credits from the GitHub claims repository only"
    # The cheap exclusions run over the whole queue, so entries that cannot be audited never
    # starve the ones behind them; only the lease attempts are bounded.
    skipped, candidates = [], []
    for candidate in prefer_independent(due, ctx):
        why = skip_reason(candidate, ctx, now)
        if why is None:
            candidates.append(candidate)
        else:
            skipped.append((candidate["key"], why))
    log(
        f"audit: {len(due)} section(s) due, {len(candidates)} auditable now, {remaining} audit(s) left today;"
        f" declaration validity: {validity}" + (f"; {aq.left_out_note(foreign)}" if foreign else "")
    )
    entry, claim = None, None
    if tried := candidates[:QUEUE_LIMIT]:
        claim, refused = _reserve(w.cfg, roadmap, clone, login, [ctx.area_of.get(c["key"], "") for c in tried])
        skipped += [(c["key"], why) for c, why in zip(tried, refused, strict=False)]
        if claim is not None:
            entry = tried[len(refused)]
    if skipped:
        log(f"audit: skipped {len(skipped)}: {_summary(skipped)}")
    if entry is None:
        raise NoProgress(f"audit: nothing to audit among {len(due)} due section(s)")
    try:
        return audit_entry(w, opts, roadmap, entry, ctx, clone, sources=sources, claim=claim)
    except Contended as lost:
        raise NoProgress(f"audit: {entry['key']} was not published: {lost}") from None
    except GiveUp as refused:
        record_give_up(w.cfg, entry, str(refused), time.time(), refused.hold)
        raise NoProgress(f"audit: gave up on {entry['key']} for {refused.hold // 3600} h: {refused}") from None
    finally:
        if claim is not None:
            claim.release()


class _Reservation:
    """What a round holds from before its model run until its pull request is open: its area's lease,
    and this account's audit slot for the area, which the account's other workers count as one of
    its audits today. Every section of an area at one revision publishes on the same branch, so the
    lease is the area's. An assessment that could not be published keeps the slot while it is
    retried: `park` leaves it, and a later round takes it up again under the same `owner`."""

    def __init__(self, login: str, area: str, owner: str | None = None):
        self.area, self.parked = area, False
        self.lease_key, self.slot_key = f"{CLAIM_PREFIX}/{area}", f"{SLOT_PREFIX}/{login.lower()}/{area}"
        with _on_github():  # a claim keeps the environment it is made in
            self.lease, self.slot = _claim(), _claim(owner)

    @property
    def held(self) -> bool:
        return bool(self.lease.held and self.slot.held)

    @property
    def owner(self) -> str:
        return self.slot.env["TAUCETI_WORKER_ID"]

    def take(self) -> str | None:
        """None once this round holds both leases, else why not, holding neither."""
        rc = self.lease.acquire(self.lease_key)
        if rc:
            return f"another worker is auditing {self.area}" if rc == 1 else f"its lease is unavailable (claim rc={rc})"
        rc = self.slot.acquire(self.slot_key)
        if rc:
            self.lease.release()
            if rc == 1:
                return f"this account's last audit of {self.area} is not published yet"
            return f"its audit slot is unavailable (claim rc={rc})"
        return None

    def renew(self) -> bool:
        return all([self.lease.renew(), self.slot.renew()])

    def kept(self) -> bool:
        return all([self.lease.kept(), self.slot.kept()])

    def park(self) -> None:
        """Extend the slot for as long as an unpublished assessment is retried, and leave it in place on
        release. Contended when it had lapsed. NoProgress when claim.sh fails, which says nothing about
        who holds the slot: it lapses with its present term, and `resume` reserves anew."""
        self.parked = True
        rc = self.slot.acquire(self.slot_key, PENDING_S)
        if rc == 1 or self.slot.lapsed:
            raise Contended("this round's audit slot lapsed")
        if rc:
            raise NoProgress(
                f"audit: the assessment of {self.area} waits for a later round:"
                f" its audit slot could not be extended (claim rc={rc})"
            )

    def release(self) -> None:
        self.lease.release()
        if not self.parked:
            self.slot.release()


def _slots(login: str) -> dict[str, str | None]:
    """`{area: owner}` for the audit slots `login`'s workers hold. A lease that cannot be read (it was
    renewed or released since the listing) counts as held, by None. claim.sh reads the leases after it
    has listed them, so a slot counts when the term read ran at the start of the listing: its holder
    may have renewed it since."""
    with _on_github():
        claim = _claim()
    begun = time.time()
    try:
        listing = claim._run("list", "--full", f"{SLOT_PREFIX}/{login.lower()}", text=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise NoProgress(f"audit: the audits {login} has under way cannot be read ({type(error).__name__})") from None
    if listing.returncode:
        raise NoProgress(f"audit: the audits {login} has under way cannot be read (claim rc={listing.returncode})")
    out = {}
    for line in listing.stdout.splitlines():
        key, _, text = line.partition("\t")
        try:
            lease = json.loads(text)
        except ValueError:
            lease = None
        lease = lease if isinstance(lease, dict) else {}
        expires = lease.get("expires_at")
        if type(expires) is not int or expires > begun:
            out[key.rpartition("/")[2]] = lease.get("owner")
    return out


def _reserve(cfg, roadmap, clone: Path, login: str, areas: list[str], resuming: dict | None = None):
    """`(reservation, refusals)`: a `_Reservation` of the first of `areas` this round can have, or None,
    and why it cannot have each one before that. NoProgress when `login` has no audit left today.

    The audits counted are those recorded, those in open pull requests and those its other workers
    have a slot for. The account's budget lease is held from the count until the slot is taken, so two
    workers cannot both take the last one. An audit moves from its slot to a pull request to the
    roadmap's main and is read in that order: one that moves meanwhile is seen twice, not missed.
    `resuming` is the unpublished assessment being published, which is not counted against itself.
    An area whose assessments changed on the roadmap's main since the clone was refreshed is refused:
    the round's queue was built without them."""
    from .credits import same_account

    with _on_github():
        budget = _claim()
    for wait in (*BUDGET_WAITS, 0):
        rc = budget.acquire(f"{BUDGET_PREFIX}/{login.lower()}")
        if rc != 1 or not wait:
            break
        time.sleep(wait)
    if rc:
        why = "another worker of the account is counting them" if rc == 1 else f"claim rc={rc}"
        raise NoProgress(f"audit: the audits {login} has left cannot be counted ({why})")
    try:
        slots, opened, limit = _slots(login), roadmap.open_assessments(), audits_per_day()
        with _on_github():
            fetched = _git(clone, "fetch", "-q", "origin")
        if fetched.returncode:
            raise Die(f"audit: refreshing the roadmap clone {clone} failed")
        saved = resuming or {}
        recorded = [
            *aq.assessment_records_at(clone, f"origin/{ROADMAP_BASE}"),
            *records(clone, without=saved.get("branch")),
        ]
        now = time.time()
        left = aq.audits_remaining(limit, recorded, login, now) - spent_elsewhere(opened, clone, login, now)
        # A slot is taken only while its area has no open assessment, so one whose area has one of this
        # account's is that pull request's; another account's says nothing of the slot. And the slot of this worker's own unpublished assessment is its local branch's.
        pending = {path.stem: _read_json(path).get("owner") for path in _pending_dir(cfg).glob("*.json")}
        ours = {a for a, rows in opened.items() if any(same_account(row["author"], login) for row in rows)}
        under_way = [a for a, by in slots.items() if a not in ours and (by is None or by not in pending.values())]
        if left <= len(under_way):
            raise NoProgress(
                f"audit: no audits left today ({limit} a day for {login}"
                + (f"; under way: {', '.join(sorted(under_way))})" if under_way else ")")
            )
        refused = []
        for area in areas:
            if not _CLAIM_KEY.fullmatch(area):
                refused.append(f"its roadmap {area!r} cannot be leased")
                continue
            if area in opened and resuming is None:  # publishing finds it too, and drops the assessment
                refused.append(f"an assessment pull request for {area} is open (#{opened[area][0]['number']})")
                continue
            if area in pending and resuming is None:
                refused.append(f"this worker's last audit of {area} is not published yet")
                continue
            if resuming is None and _assessed_since(clone, "HEAD", area):
                refused.append(f"an assessment of {area} landed since this round began")
                continue
            claim = _Reservation(login, area, saved.get("owner"))
            if why := claim.take():
                refused.append(why)
                continue
            if not _held(budget):  # another worker may have counted since, without this slot
                claim.release()
                raise NoProgress(f"audit: the lease to count the audits {login} has left lapsed")
            return claim, refused
        return None, refused
    finally:
        budget.release()


def _held(claim) -> bool:
    """Whether `claim` has held what it took without a break, renewing it for a full term from now. Its
    owner can still renew a lease that ran out, but another worker may have counted the account's audits
    without it meanwhile and taken the last one."""
    return claim is None or (bool(claim.held) and claim.kept())


@contextlib.contextmanager
def _renewing(claim):
    """Keep what `claim` holds through a model run, which may outlast its term."""
    if claim is None:
        yield
        return
    stop = threading.Event()

    def renew():
        while claim.held and not stop.wait(RENEW_S):
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                claim.renew()

    thread = threading.Thread(target=renew, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


# --- unpublished assessments ------------------------------------------------------------------------


def _pending_dir(cfg) -> Path:
    return audit_dir(cfg) / "pending"


def _git(clone: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(clone), *args], capture_output=True, text=True)


def _assessed_since(clone: Path, base: str, area: str) -> bool:
    """Whether the assessments of `area` on the roadmap's main, as last fetched, differ from those at `base`."""
    paths = [f"{directory}/{area}/ASSESSMENTS.md" for directory in ("TauCetiRoadmap", "Completed")]
    return _git(clone, "diff", "--quiet", base, f"origin/{ROADMAP_BASE}", "--", *paths).returncode != 0


def _publish(cfg, roadmap, clone: Path, saved: dict, login: str, claim) -> str:
    """Publish the committed assessment `saved` describes, keeping it in `pending` until that has
    succeeded or another writer has the area, so a failed push or pull request costs no second model
    run; `claim`'s audit slot is kept as long. Nothing is pushed before that slot is extended, nor when
    another assessment of the area landed since the branch was made. The branch is checked out and the
    caller holds `claim`."""
    area = _BRANCH.fullmatch(saved["branch"]).group(2)
    kept = _pending_dir(cfg) / f"{area}.json"
    _write_json(kept, {**saved, "owner": claim.owner})
    try:
        claim.park()
        with _on_github():
            fetched = _git(clone, "fetch", "-q", "origin")
        if fetched.returncode:
            raise Die(f"audit: refreshing the roadmap clone {clone} failed")
        if _assessed_since(clone, f"{saved['commit']}^", area):
            raise Contended(f"another assessment of {area} landed since")
        url = roadmap.publish(clone, saved["branch"], saved["title"], saved["body"], login)
    except Contended:
        kept.unlink(missing_ok=True)
        _discard(clone, saved["branch"])
        claim.parked = False
        raise
    kept.unlink(missing_ok=True)
    claim.parked = False
    return url


def _free_slot(saved: dict, area: str) -> None:
    """Give back the audit slot of the dropped assessment `saved`, where it still has it."""
    if isinstance(saved.get("owner"), str) and isinstance(saved.get("login"), str):
        claim = _Reservation(saved["login"], area, saved["owner"])
        claim.slot.acquire(claim.slot_key)
        claim.release()


def _unusable(saved: dict, clone: Path, login: str, now: float) -> str | None:
    """Why the unpublished assessment `saved` cannot be published any more, or None."""
    m = _BRANCH.fullmatch(str(saved.get("branch")))
    if m is None or not all(isinstance(saved.get(k), str) for k in ("commit", "path", "title", "body", "login")):
        return "its receipt is unreadable"
    if saved["login"] != login:
        return f"it was made as {saved['login']}"
    if not now - PENDING_S < saved.get("at", 0) <= now + 60:
        return "it is more than a day old"
    if (
        _git(clone, "rev-parse", "--verify", "--quiet", f"refs/heads/{saved['branch']}").stdout.strip()
        != saved["commit"]
    ):
        return "its local branch moved"
    # Any other change to the file since means another assessment landed, and this one cannot merge.
    base = f"{saved['commit']}^"
    if _git(clone, "diff", "--quiet", base, f"origin/{ROADMAP_BASE}", "--", saved["path"]).returncode:
        return "the roadmap's assessments changed since"
    return None


def resume(w, roadmap, clone: Path, login: str, now: float) -> bool:
    """Publish one assessment an earlier round committed and could not publish; whether one was.
    One already published (its pull request may since be closed) or no longer usable is dropped."""
    for path in sorted(_pending_dir(w.cfg).glob("*.json")):
        saved, area = _read_json(path), path.stem
        why = _unusable(saved, clone, login, now)
        if why is None and (url := roadmap.find_published(saved["branch"], saved["commit"])):
            why = f"it is published as {url}"
        elif why and _BRANCH.fullmatch(str(saved.get("branch"))):
            _discard(clone, saved["branch"])
        if why:
            log(f"audit: the unpublished assessment of {area} is dropped: {why}")
            path.unlink(missing_ok=True)
            _free_slot(saved, area)
            continue
        claim, refused = _reserve(w.cfg, roadmap, clone, login, [area], resuming=saved)
        if claim is None:
            log(f"audit: the unpublished assessment of {area} waits: {refused[0]}")
            continue
        try:
            if _git(clone, "checkout", "-q", "-f", saved["branch"]).returncode:
                raise Die(f"audit: checking out {saved['branch']} failed")
            if not _held(claim):
                log(f"audit: the unpublished assessment of {area} waits: its lease or its audit slot lapsed")
                claim.parked = True  # what is left of its slot stays its own
                # The round goes on to audit an entry, whose branch starts from what is checked out.
                if _git(clone, "checkout", "-q", "-f", ROADMAP_BASE).returncode:
                    raise Die(f"audit: checking out {ROADMAP_BASE} failed")
                continue
            url = _publish(w.cfg, roadmap, clone, saved, login, claim)
            log(f"audit: {saved['title']}: published from an earlier round → {url}")
            return True
        except Contended as lost:
            log(f"audit: the unpublished assessment of {area} is dropped: {lost}")
        finally:
            claim.release()
    return False


def _entry_refusal(stage: str, proc) -> str | None:
    """The audit command's refusal of the entry (exit 1 with `audit STAGE: ...` last on standard
    error), or None for any other failure."""
    if proc.returncode != 1:
        return None
    lines = [line for line in (proc.stderr or "").splitlines() if line.strip()]
    prefix = f"audit {stage}: "
    return lines[-1][len(prefix) :].strip() if lines and lines[-1].startswith(prefix) else None


def _not_landed(facts: dict) -> list[str]:
    """The markers the audit facts place no pull request of on the documented library's history: the
    model would be asked to judge work it cannot see."""
    return [
        str(row.get("ref"))
        for row in facts.get("evidence") or []
        if row.get("kind") == "marker"
        and row.get("pulls")
        and all(pull.get("status") == "not-landed" for pull in row["pulls"])
    ]


def _round_dir(cfg, key: str) -> Path:
    rounds = audit_dir(cfg) / "rounds"
    rounds.mkdir(parents=True, exist_ok=True)
    old = sorted(rounds.iterdir(), key=lambda p: p.stat().st_mtime)
    for path in old[: max(0, len(old) - KEEP_ROUNDS + 1)]:
        shutil.rmtree(path, ignore_errors=True)
    # A plan keeps its own copy of both documentation files, about 100 MB; `latest_statements` needs one,
    # and the newest round may have ended before its plan.
    planned = [p for p in old[max(0, len(old) - KEEP_ROUNDS + 1) :] if any(p.glob("plan.json.statements-*"))]
    for path in planned[:-1]:
        for bundle in path.glob("plan.json.*.json.gz"):
            bundle.unlink(missing_ok=True)
    return Path(tempfile.mkdtemp(prefix=f"{time.strftime('%Y%m%d-%H%M%S')}-{key}-", dir=rounds))


def audit_entry(w, opts, roadmap, entry: dict, ctx: Context, clone: Path, *, sources, claim) -> int:
    """Audit one entry and open its pull request. GiveUp when the audit command refuses the entry;
    Contended, with the local branch removed so it spends no audit, when `claim` (`_Reservation`)
    lapsed or another writer published first."""
    from .agents import run_agent_host
    from .work_units import _progress_tool_failed

    key = entry["key"]
    work = _round_dir(w.cfg, key)
    queue, evidence, material = work / "queue.json", work / "evidence.json", work / "material.json"
    plan, facts, answer = work / "plan.json", work / "facts.json", None
    queue.write_text(json.dumps(queue_entry_file(entry), indent=1) + "\n", encoding="utf-8")
    evidence.write_text(json.dumps(evidence_file(entry, ctx, sources), indent=1) + "\n", encoding="utf-8")
    log(f"audit: {key} ({entry['reason']}, {len(entry['evidence'])} piece(s) of evidence)")

    made = subprocess.run(material_argv(key), cwd=clone, capture_output=True, text=True, errors="replace")
    if made.returncode:
        raise GiveUp(f"material: {_last_line(made.stderr) or f'exit {made.returncode}'}")
    material.write_text(made.stdout, encoding="utf-8")

    def tool(*args: str):
        return run_tool(w.cfg, *args)

    def mechanical(stage: str, *args: str):
        proc = tool(stage, *args)
        if proc.returncode == 0:
            return proc
        if proc.returncode == EX_GENERATION_CHANGED:
            raise NoProgress(f"audit: the documentation is redeploying ({stage}); {key} waits for the next round")
        if proc.returncode == EX_UNAVAILABLE:
            raise NoProgress(f"audit: {stage} waits for the documentation: {_last_line(proc.stderr)}")
        if (refused := _entry_refusal(stage, proc)) is not None:
            raise GiveUp(f"{stage}: {refused}")
        raise Die(_progress_tool_failed(w, f"audit-{stage}", proc))

    code = str(w.cfg.checkout)
    mechanical(
        "plan",
        "--queue",
        str(queue),
        "--key",
        key,
        "--material",
        str(material),
        "--evidence-file",
        str(evidence),
        "--code-dir",
        code,
        "--ref",
        content_ref(w.cfg.checkout),
        "--out",
        str(plan),
    )
    mechanical("facts", "--plan", str(plan), "--code-dir", code, "--out", str(facts))
    if away := _not_landed(_read_json(facts)):
        raise GiveUp(f"marker {', '.join(away)} is not on the documented library's history", hold=UNREADABLE_S)
    text = mechanical("prompt", "--plan", str(plan), "--facts", str(facts)).stdout
    if not text.strip():
        raise Die("audit: the prompt is empty")

    writing = Path(tempfile.mkdtemp(prefix="auditor-", dir=work))
    answer = writing / ANSWER
    prompt = text + ANSWER_NOTE.format(path=answer)
    refusal = ""
    for attempt in (1, 2):
        if attempt == 2:
            log(f"audit: {key}: answer refused ({refusal}); asking once more")
            prompt += REFUSAL_NOTE.format(path=answer, reason=refusal)
        if not _held(claim):
            raise Contended("this round's lease on the area or its audit slot lapsed")
        with _renewing(claim):
            rc = run_agent_host(writing, prompt, opts.work_model, w.cfg.logdir, quota_cfg=w.cfg)
        if rc != 0:
            from .claude_api import blocked_failure

            if failure := blocked_failure():
                raise failure
            raise Die(f"audit: the auditing agent exited {rc}")
        if not answer.is_file() or not answer.read_text(encoding="utf-8", errors="replace").strip():
            refusal = f"no answer was written to {answer}"
            continue
        checked = tool("check", "--plan", str(plan), "--facts", str(facts), "--answer", str(answer))
        if checked.returncode == 0:
            refusal = ""
            break
        found = [line[5:].strip() for line in (checked.stdout or "").splitlines() if line.startswith("FAIL:")]
        if checked.returncode != 1 or not found:
            raise Die(_progress_tool_failed(w, "audit-check", checked))
        refusal = found[-1]
    if refusal:
        raise GiveUp(f"the answer was refused twice: {refusal}")

    applied = mechanical(
        "apply",
        "--plan",
        str(plan),
        "--facts",
        str(facts),
        "--answer",
        str(answer),
        "--roadmap-dir",
        str(clone),
        "--auditor",
        ctx.login,
    )
    out = applied.stdout or ""
    branch, path = _field(out, "branch"), _field(out, "path")
    verdicts = [line for line in out.splitlines() if line.startswith("record ")]
    named, records_file = _BRANCH.fullmatch(branch), _RECORDS_PATH.fullmatch(path)
    if not named or not records_file or named.group(2) != records_file.group(1):
        raise Die(f"audit: apply named no assessment branch and file of one roadmap: {_last_line(out)!r}")
    revision = named.group(1)
    title = f"Assess {key} at {revision}"
    with _on_github():
        commit = _commit(clone, branch, path, title, ctx.login)
    body = f"Assessment of `{key}` against the library at `{revision}`, queued as `{entry['reason']}`.\n\n" + "".join(
        f"- {line}\n" for line in verdicts
    )
    if not _held(claim):
        _discard(clone, branch)
        raise Contended("this round's lease on the area or its audit slot lapsed")
    saved = {"branch": branch, "commit": commit, "path": path, "title": title, "body": body, "login": ctx.login}
    url = _publish(w.cfg, roadmap, clone, {**saved, "at": int(time.time())}, ctx.login, claim)
    log(f"audit: {key}: {', '.join(verdicts) or 'recorded'} → {url or branch}")
    return 0


def _last_line(text: str | None) -> str:
    return next((line.strip() for line in reversed((text or "").splitlines()) if line.strip()), "")


def _discard(clone: Path, branch: str) -> None:
    for args in (["checkout", "-q", "-f", ROADMAP_BASE], ["branch", "-q", "-D", branch]):
        subprocess.run(["git", "-C", str(clone), *args], capture_output=True, text=True)


def _commit(clone: Path, branch: str, path: str, title: str, login: str) -> str:
    """Commit `path` on a fresh `branch`; the commit."""

    def git(*args):
        result = subprocess.run(["git", "-C", str(clone), *args], capture_output=True, text=True)
        if result.returncode:
            raise Die(f"audit: git {args[0]} in {clone} failed: {result.stderr.strip()[-300:]}")
        return result.stdout.strip()

    configured = subprocess.run(["git", "-C", str(clone), "config", "user.email"], capture_output=True, text=True)
    identity = []
    if configured.returncode or not configured.stdout.strip():
        identity = ["-c", f"user.name={login}", "-c", f"user.email={login}@users.noreply.github.com"]
    git("checkout", "-q", "-B", branch)
    git("add", "--", path)
    git(*identity, "commit", "-q", "-m", title)
    return git("rev-parse", "HEAD")
