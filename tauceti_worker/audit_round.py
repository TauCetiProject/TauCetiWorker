"""Audit rounds: one goal section audited per round, published as an assessment pull request.

docs/audit-queue.md#audit-rounds has the steps, when a round is eligible and why a round takes one
entry. In short: refresh the roadmap clone, the lists snapshot, the content checkout and the credit
store; count the audits left today; fetch the statements export; build the queue (audit_queue)
from those inputs and the source's pull requests; take the first entry that can be audited now
(`skip_reason`, then its lease); run the Progress repository's audit command (material, plan, facts,
prompt), the model, `check` (one retry with the refusal) and `apply`; commit the record(s) on
`assess/<R7>/<Area>`, push and open the pull request through the roadmap repository's publisher.

    audit_due(cfg, counters)         the survey's cheap verdict, never raising
    do_audit(w, sv, c, opts, bubble) the round
    landings(source, sections, ...)  landing rows: the listing and every verified landing kept
    tool_argv / material_argv        the command lines the round runs
    skip_reason(entry, ctx, now)     why an entry cannot be audited now, or None
    GitHubRoadmap                    where assessment pull requests are opened
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import audit_queue as aq
from .config import Die, NoProgress, audit_goals, audits_enabled, audits_per_day, log
from .constants import AUDIT_ATTEMPT_KEY, AUDIT_ERROR_KEY, ROADMAP

QUEUE_LIMIT = 10
MAX_ENRICHED = 40  # pr_view reads per round: cited rebuilds, landing commits, stale kept rows
REREAD_S = aq.DAY_S  # a kept landing the listing no longer shows is read again at most this often
MAX_AUDIT_ERRORS = 3
ERROR_BACKOFF_S = 6 * 3600
GIVE_UP_S = aq.DAY_S
KEEP_ROUNDS = 10  # round directories kept for diagnosis
CLAIM_PREFIX = "audit-area"
TOOL_ENV = "TAUCETI_AUDIT_TOOL"
MATERIAL_SCRIPT = ".github/scripts/gen_goals.py"
EVIDENCE_SCHEMA = "tauceti-audit-evidence/v1"
ROADMAP_BASE = "main"
ANSWER = "answer.md"
EX_GENERATION_CHANGED = 76
_BRANCH = re.compile(r"assess/([0-9a-f]{7})/([A-Za-z0-9]+)")
_ANY_ASSESSMENT = re.compile(r"assess/[^/]+/([A-Za-z0-9]+)")
OPEN_LIST_LIMIT = 1000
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
    """The audit command, or the round, refuses this entry; the next rounds pass it over for a day."""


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
    """The roadmap repository's section material for `key`, run in a roadmap checkout."""
    return ["python3", MATERIAL_SCRIPT, "--material", key]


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


def records(clone: Path) -> list[dict]:
    """Every assessment record of the clone's checked-out tree and of its local `assess/*` branches."""
    out = aq.read_assessments(clone)
    for branch in local_branches(clone):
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


def record_give_up(cfg, entry: dict, why: str, now: float) -> None:
    """Pass `entry` over until a day from `now`, while its fingerprint and evidence stay the same."""
    value = {k: v for k, v in given_up(cfg).items() if isinstance(v, dict) and v.get("until", 0) > now}
    value[entry["key"]] = {
        "fp": entry["fp"],
        "evidence": _evidence_digest(entry),
        "until": int(now + GIVE_UP_S),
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
    record; `open_areas` maps a roadmap area to an open assessment pull request for it, from any
    account."""

    login: str
    credits: dict = field(default_factory=dict)
    area_of: dict = field(default_factory=dict)
    open_areas: dict = field(default_factory=dict)
    given_up: dict = field(default_factory=dict)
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
    area = ctx.area_of.get(entry["key"])
    if area in ctx.open_areas:
        return f"an assessment pull request for {area} is open (#{ctx.open_areas[area]})"
    held = ctx.given_up.get(entry["key"])
    if (
        isinstance(held, dict)
        and held.get("until", 0) > now
        and held.get("fp") == entry["fp"]
        and held.get("evidence") == _evidence_digest(entry)
    ):
        return f"given up until {_clock(held['until'])}: {held.get('why', '')}"
    return None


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


def landings(source, sections, memory: Path | None = None, cited=()) -> list[dict]:
    """The source's open and recently merged pull requests as landing rows (audit_queue.landing_facts),
    a queue landing with the commit its proof established, together with every verified landing an
    earlier round kept. The merged listing is cut at MERGED_LIMIT, so each verified landing with a
    marker is kept in `memory` as last observed and rebuilt from there once it leaves the listing.

    `memory` is `{"kept": {"<source>#<number>": row}, "resolved": {...: {revision, merged_at?,
    queue?}}, "tried": {...: time}, "seen": {...: time}}`. Reads by `pr_view` share one budget of
    MAX_ENRICHED a round, the least recently asked first and on a tie a rebuild first: rebuilding
    each pull request of `cited` that is neither listed nor kept, and the merge commit and
    time of a merged row whose marker names one of `sections`. Reads left over re-read kept rows the
    listing no longer shows, cited or naming one of `sections`, neither observed nor asked for
    REREAD_S, the least recently observed or asked first. A listed row replaces a kept one for the round; a kept row is dropped
    once its pull request is seen open again, and kept when a later queue proof fails, which cannot
    be told from a failed read. Every row names the repository the source reads (`source`); of
    `cited` (marker refs) the source reads only those that name its own pull requests."""
    from .config import SourceUnavailable
    from .github import _parse_iso8601
    from .targets import MERGED_LIMIT, MERGED_SEARCH, _markers, content_base

    rows = source.open_prs()
    if rows is None:
        raise SourceUnavailable("open pull requests are unavailable")
    rows = [*rows, *source.merged_prs(f"{MERGED_SEARCH} base:{content_base()} sort:updated-desc", limit=MERGED_LIMIT)]
    saved = _read_json(memory)
    kept, resolved, tried, seen = (
        saved.get(name) if isinstance(saved.get(name), dict) else {} for name in ("kept", "resolved", "tried", "seen")
    )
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

    keys = {(s.area, s.key) for s in sections}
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
    wanted += [(0, {"number": n}) for n in sorted(set(cited) - present)]

    def asked(item):
        at = tried.get(key(item[1]), 0)
        return (at if isinstance(at, (int, float)) else 0, item[0], item[1]["number"])

    reads = sorted(wanted, key=asked)[:MAX_ENRICHED]
    reading = {f["number"] for _, f in reads}

    def stale(n):
        # A failed read moves `tried` and not `seen`: by the later of the two, a row read this round
        # goes behind every row not read since, so rows that keep failing cannot hold the budget.
        at = [t for t in (seen.get(held[n]), tried.get(held[n])) if isinstance(t, (int, float))]
        return max(at, default=0)

    due = {
        n
        for n, k in held.items()
        if n not in listed
        and n not in reading
        and now - stale(n) >= REREAD_S
        and (n in cited or any(m in keys for m, _ in _markers(_kept_fact(kept[k])["body"])))
    }
    reads += [(0, {"number": n}) for n in sorted(due, key=lambda n: (stale(n), n))[: MAX_ENRICHED - len(reads)]]
    for rank, fact in reads:
        view = source.pr_view(fact["number"], _VIEW_FIELDS if rank == 0 else ["mergedAt", "mergeCommit"]) or {}
        tried[key(fact)], changed = now, True
        if rank == 0:
            if view.get("number") != fact["number"] or not isinstance(view.get("body"), str):
                continue
            found = aq.landing_facts([{**view, "state": str(view.get("state", "")).upper()}], source, queued())
            if not found:
                continue
            fact = found[0]
            observe(fact, view)
            row = kept.get(key(fact))
            if isinstance(row, dict) and row.get("markers"):
                fact = rebuilt(key(fact), row)
            facts = [f for f in facts if f["number"] != fact["number"]]
            facts.append(fact)
            if fact["state"] != "MERGED":
                if key(fact) in kept:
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
        _write_json(memory, {"kept": kept, "resolved": resolved, "tried": tried, "seen": seen})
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


def evidence_file(entry: dict, ctx: Context, source) -> dict:
    """The `tauceti-audit-evidence/v1` document for `entry`: each credit with its record, each marker
    with the author, title and body the source reports (left out when it cannot be read)."""
    out = []
    for e in entry["evidence"]:
        if e["kind"] == "credit":
            out.append({"kind": "credit", "ref": e["ref"], "record": ctx.credits[e["ref"]][1].data})
            continue
        item = {"kind": "marker", "ref": e["ref"]}
        number = aq.ref_number(aq.source_of(source) or aq.CONTENT_SOURCE, e["ref"])
        view = {} if number is None else source.pr_view(number, ["author", "title", "body"]) or {}
        author = (view.get("author") or {}).get("login")
        if isinstance(author, str) and author:
            item["author"] = author
        for name in ("title", "body"):
            if isinstance(view.get(name), str):
                item[name] = view[name]
        out.append(item)
    return {"schema": EVIDENCE_SCHEMA, "evidence": out}


def queue_entry_file(entry: dict) -> dict:
    """`entry` alone as a queue file, without `chains` and `marks`, which the audit command does not take."""
    return aq.queue_file([{k: v for k, v in entry.items() if k not in ("chains", "marks")}])


# --- the roadmap repository ------------------------------------------------------------------------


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

    def login(self) -> str:
        from .github import _github_me

        return _github_me()

    def open_assessments(self) -> dict[str, int]:
        """`{area: number}` for the open pull requests from a head branch `assess/*/<Area>`, whoever
        opened them and from whichever fork: one listing of the repository's open pull requests."""
        p = self._gh(
            [
                "pr",
                "list",
                "--repo",
                self.repo,
                "--state",
                "open",
                "--limit",
                str(OPEN_LIST_LIMIT),
                "--json",
                "number,headRefName",
            ]
        )
        if p.returncode:
            raise Die(f"audit: cannot list open pull requests in {self.repo}: {(p.stderr or '').strip()[-200:]}")
        rows = json.loads(p.stdout or "[]")
        if len(rows) >= OPEN_LIST_LIMIT:
            # A cut listing could hide an area's open assessment, and a second one would collide with it.
            raise Die(f"audit: {self.repo} has {OPEN_LIST_LIMIT} or more open pull requests; the listing is cut")
        out = {}
        for row in sorted(rows, key=lambda r: r["number"]):
            m = _ANY_ASSESSMENT.fullmatch(str(row.get("headRefName") or ""))
            if m:
                out.setdefault(m.group(1), row["number"])
        return out

    def push_owner(self, login: str) -> str:
        """The account whose copy of the repository the branch is pushed to: the repository's owner
        when this account may push there, else this account's fork, made when missing."""
        from .github import can_push

        if can_push(self.repo) is True:
            return self.repo.split("/")[0]
        name = self.repo.split("/")[1]
        self._gh(["repo", "fork", self.repo, "--clone=false"])
        p = self._gh(["api", f"repos/{login}/{name}", "--jq", ".parent.full_name"])
        if p.returncode or (p.stdout or "").strip().casefold() != self.repo.casefold():
            raise Die(f"audit: no fork of {self.repo} under {login} to push to")
        return login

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
        area = _BRANCH.fullmatch(branch).group(2)
        owner = self.push_owner(login)
        url = f"{self.base_url}/{owner}/{self.repo.split('/')[1]}"
        ref = f"refs/heads/{branch}"
        if area in (found := self.open_assessments()):
            raise Contended(f"an assessment pull request for {area} is open (#{found[area]})")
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
                    f"{owner}:{branch}",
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


def _claim():
    from .work_units import _ProgressClaim

    return _ProgressClaim()


def do_audit(w, sv, c, opts, bubble, *, roadmap=None) -> int | None:
    if not audits_enabled() or audits_per_day() == 0:
        raise NoProgress("audit: audit rounds are off")
    w.counters.write(AUDIT_ATTEMPT_KEY, int(time.time()))
    try:
        rc = _round(w, opts, roadmap or GitHubRoadmap())
    except Die:
        w.counters.incr(AUDIT_ERROR_KEY)
        raise
    w.counters.write(AUDIT_ERROR_KEY, 0)
    return rc


def _round(w, opts, roadmap) -> int | None:
    from . import credits
    from .agents import fetch_ref, prepare_checkout
    from .audits_cli import _goals
    from .worker_sources import current

    limit, now = audits_per_day(), time.time()
    login = roadmap.login()
    clone = clone_dir(w.cfg)
    if not refresh_clone(clone, roadmap.clone_url):
        raise Die(f"audit: refreshing the roadmap clone {clone} failed")
    recorded = records(clone)
    remaining = aq.audits_remaining(limit, recorded, login, now)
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

    names = audit_goals()
    try:
        chosen, _ = aq.sections(_goals(lists, names or [], names is None), clone)
        classifications, _ = aq.read_classifications(clone)
        inputs = aq.Inputs(now=now, assessments=aq.read_assessments(clone), classifications=classifications)
        inputs.ledger = ledger
        inputs.landings = landings(w.gh, chosen, _landings_file(w.cfg), cited_markers(recorded, chosen))
        inputs.revisions.update(aq.content_positions(w.cfg.checkout))
        statements, validity = round_statements(w.cfg)
        if statements is not None:
            inputs.validity = (aq.StatementsValidity(statements),)
        due = aq.entries(chosen, inputs)
        foreign = aq.left_out(chosen, inputs.landings)
    except aq.AuditQueueError as error:
        raise Die(f"audit: {error}") from None
    ctx = Context(
        login=login,
        credits=credit_index(ledger),
        area_of={s.key: s.area for s in chosen},
        open_areas=roadmap.open_assessments(),
        given_up=given_up(w.cfg),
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
    for candidate in candidates[:QUEUE_LIMIT]:
        claim, why = _lease(ctx.area_of.get(candidate["key"], ""))
        if why is None:
            entry = candidate
            break
        skipped.append((candidate["key"], why))
    if skipped:
        log(f"audit: skipped {len(skipped)}: {_summary(skipped)}")
    if entry is None:
        raise NoProgress(f"audit: nothing to audit among {len(due)} due section(s)")
    try:
        return audit_entry(w, opts, roadmap, entry, ctx, clone, source=w.gh, claim=claim)
    except Contended as lost:
        raise NoProgress(f"audit: {entry['key']} was not published: {lost}") from None
    except GiveUp as refused:
        record_give_up(w.cfg, entry, str(refused), time.time())
        raise NoProgress(f"audit: gave up on {entry['key']} for a day: {refused}") from None
    finally:
        if claim is not None:
            claim.release()


def _lease(area: str):
    """`(claim, None)` once this round holds `area`'s lease, else `(None, why not)`. Every section of
    an area at one revision publishes on the same branch, so the lease is the area's, held from
    the open pull request check to publication."""
    if not _CLAIM_KEY.fullmatch(area):
        return None, f"its roadmap {area!r} cannot be leased"
    claim = _claim()
    rc = claim.acquire(f"{CLAIM_PREFIX}/{area}")
    if rc == 0:
        return claim, None
    claim.release()
    return None, f"another worker is auditing {area}" if rc == 1 else f"its lease is unavailable (claim rc={rc})"


def _entry_refusal(stage: str, proc) -> str | None:
    """The audit command's refusal of the entry (exit 1 with `audit STAGE: ...` last on standard
    error), or None for any other failure."""
    if proc.returncode != 1:
        return None
    lines = [line for line in (proc.stderr or "").splitlines() if line.strip()]
    prefix = f"audit {stage}: "
    return lines[-1][len(prefix) :].strip() if lines and lines[-1].startswith(prefix) else None


def _round_dir(cfg, key: str) -> Path:
    rounds = audit_dir(cfg) / "rounds"
    rounds.mkdir(parents=True, exist_ok=True)
    old = sorted(rounds.iterdir(), key=lambda p: p.stat().st_mtime)
    for path in old[: max(0, len(old) - KEEP_ROUNDS + 1)]:
        shutil.rmtree(path, ignore_errors=True)
    return Path(tempfile.mkdtemp(prefix=f"{time.strftime('%Y%m%d-%H%M%S')}-{key}-", dir=rounds))


def audit_entry(w, opts, roadmap, entry: dict, ctx: Context, clone: Path, *, source, claim=None) -> int:
    """Audit one entry and open its pull request. GiveUp when the audit command refuses the entry;
    Contended, with the local branch removed so it spends no audit, when `claim` (the area's lease)
    lapsed or another writer published first."""
    from .agents import run_agent_host
    from .work_units import _progress_tool_failed

    key = entry["key"]
    work = _round_dir(w.cfg, key)
    queue, evidence, material = work / "queue.json", work / "evidence.json", work / "material.json"
    plan, facts, answer = work / "plan.json", work / "facts.json", None
    queue.write_text(json.dumps(queue_entry_file(entry), indent=1) + "\n", encoding="utf-8")
    evidence.write_text(json.dumps(evidence_file(entry, ctx, source), indent=1) + "\n", encoding="utf-8")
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
        "--out",
        str(plan),
    )
    mechanical("facts", "--plan", str(plan), "--code-dir", code, "--out", str(facts))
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
    if not _BRANCH.fullmatch(branch) or not path:
        raise Die(f"audit: apply named no assessment branch and path: {_last_line(out)!r}")
    revision = branch.split("/")[1]
    title = f"Assess {key} at {revision}"
    _commit(clone, branch, path, title, ctx.login)
    body = f"Assessment of `{key}` against the library at `{revision}`, queued as `{entry['reason']}`.\n\n" + "".join(
        f"- {line}\n" for line in verdicts
    )
    try:
        if claim is not None and not claim.renew():
            raise Contended("this round's lease on the area lapsed")
        url = roadmap.publish(clone, branch, title, body, ctx.login)
    except Contended:
        _discard(clone, branch)
        raise
    log(f"audit: {key}: {', '.join(verdicts) or 'recorded'} → {url or branch}")
    return 0


def _last_line(text: str | None) -> str:
    return next((line.strip() for line in reversed((text or "").splitlines()) if line.strip()), "")


def _discard(clone: Path, branch: str) -> None:
    for args in (["checkout", "-q", "-f", ROADMAP_BASE], ["branch", "-q", "-D", branch]):
        subprocess.run(["git", "-C", str(clone), *args], capture_output=True, text=True)


def _commit(clone: Path, branch: str, path: str, title: str, login: str) -> None:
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
