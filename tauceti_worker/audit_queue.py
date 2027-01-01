"""The audit queue: the sections of a goal that are due for an audit, in the order to audit them.

docs/audit-queue.md has the rules. Each section is judged by `tauceti_tools.section_state.effective`
from the records about it, and the sections it calls due for audit become the entries of a
`tauceti-audit-queue/v1` file:

    {"schema": "tauceti-audit-queue/v1", "entries": [
      {"key": "Area.1.1", "fp": "<12 hex>", "fp_rule": 1, "reason": "unconfirmed-credit",
       "evidence": [{"kind": "credit", "ref": "<record id>"}, {"kind": "marker", "ref": "102"}],
       "chains": ["<credit ref>"], "marks": ["<ref>"],
       "last_assessed": {"revision": "<40 hex>", "id": "<64 hex>"}}]}

`evidence` is the state's `due_evidence`, the evidence behind its reason, in the form `audit plan
--evidence KIND:REF` takes, at most 20 (uncut for `conflicting-assessments`); `chains` and `marks`,
present only when due, name what is due but cannot be cited (`entry_for`); `last_assessed`,
present when the section's current text has an assessment, names the latest. Order: by the position of the reason in `section_state.REASONS`, then oldest evidence first
(a credit's `created_at`, a pull request's `merged_at`; evidence of unknown age counts as oldest), so
a section waiting longest is audited first within its reason and none waits behind newer arrivals
forever; then by key.

An assessment already settles what it covers: `effective` takes the assessments, and a section
whose evidence an assessment judged at a revision holding all the material it cites is not due.
This module only gathers records; it decides nothing about a section itself.

Everything is read from local inputs: a roadmap checkout (goal items, `ASSESSMENTS.md`, fingerprint
classifications), a clone holding the credit refs, a file of target landings, a statements export
and a content checkout. Fetching them is the caller's.

    sections(targets, roadmap)                 the list's items as section specs
    Inputs                                     every record source, read once
    Index(inputs)                              the records by section, for judging many sections
    gather(section, inputs, index)             the records about one section
    state_of(section, inputs, index)           its effective state, and those records
    entries(sections, inputs)                  the due sections, in queue order
    queue_file(entries, limit)                 the `tauceti-audit-queue/v1` document
    StatementsValidity(statements)             declaration validity from a statements export
    landing_facts(rows, source)                pull request rows as `tauceti-target-landings/v1` rows
    marker_ref(source, number)                 the evidence ref of a landing, or None
    landed_markers(section, landings, base)    the verified landings whose marker names a section
    at_current_text(section, records, changes) its assessments at its current text, oldest first
    credit_states(section, inputs, index)      its credit pairs that count for its current text
    ref_number(source, ref)                    the inverse: the number of `source`'s pull request, or None
    left_out(sections, landings)               landings with a marker no assessment can cite
    audits_used(records, auditor, now)         this auditor's assessments in the last day
"""

from __future__ import annotations

import gzip
import json
import os
import re
import subprocess
import tomllib
import zlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from . import credits as cr
from .constants import ROADMAP_DIR, TAUCETI
from .targets import TargetItem, Targets, _markers, content_base, partial_prs, ref_key

SCHEMA = "tauceti-audit-queue/v1"
LANDINGS_SCHEMA = "tauceti-target-landings/v1"
STATEMENTS_SCHEMA = "tauceti-statements/v1"
ASSESSMENT_MARKER = "tauceti-assessment:v1"
ASSESSMENTS_FILE = "ASSESSMENTS.md"
CHANGES_DIR = "goals/fingerprint-changes"
COMPLETED_DIR = os.environ.get("TAUCETI_COMPLETED_DIR", "Completed")
FP_SHOWN = 12
GITHUB_HOST = "github.com"
# A landing's source is `host/owner/name` (with any path the forge is served under), casefolded.
CONTENT_SOURCE = f"{GITHUB_HOST}/{TAUCETI}".casefold()
# Repositories whose merges land on the content repository's mainline, whose pull requests an
# assessment cites by qualified key: Progress's variable and default, so the Worker never offers a
# ref the assessments gate would refuse.
COMMIT_SOURCES_ENV = "TAUCETI_PROGRESS_COMMIT_SOURCES"
DEFAULT_COMMIT_SOURCES = "forgejo:https://git.taucetiproject.org/TauCetiProject/TauCeti@1"
_COMMIT_SOURCE = re.compile(r"(forgejo|github):(https?://[^/\s?#@]+)/([^/\s?#@]+)/([^/\s?#@]+)@([1-9][0-9]*)")
# One assessment record lists at most this much evidence.
MAX_EVIDENCE = 20
DAY_S = 86400

_RECORD_RE = re.compile(r"^<!--" + re.escape(ASSESSMENT_MARKER) + r" (\{[^\n]*?\})-->$", re.M)
_HEADER_RE = re.compile(r"^<!--" + re.escape(ASSESSMENT_MARKER), re.M)
_SHA40 = re.compile(r"[0-9a-f]{40}")
_FP = re.compile(r"[0-9a-f]{12,64}")
_AT = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})Z")


class AuditQueueError(Exception):
    """An input cannot be read as its format says; the message names it."""


def _state():
    try:
        from tauceti_tools import section_state
        from tauceti_tools.section_state import carried_texts  # noqa: F401
    except ImportError as error:
        raise AuditQueueError(
            f"tauceti_tools.section_state is not importable ({error}); the audit queue needs a TauCetiTools "
            "checkout that has it with carried_texts"
        ) from None
    return section_state


def shown(fp: str) -> str:
    return fp[:FP_SHOWN]


# --- sections ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Section:
    key: str
    area: str
    fp: str
    fp_rule: int
    archived: bool
    item: TargetItem | None = field(default=None, compare=False)
    context: str | None = None

    def spec(self) -> dict:
        spec = {"key": self.key, "fp": self.fp, "fp_rule": self.fp_rule, "archived": self.archived}
        return spec if self.context is None else {**spec, "context": self.context}


def archived(roadmap: Path, area: str) -> bool:
    """Whether `area` is a roadmap under `Completed/` and not an active one."""
    return (Path(roadmap) / COMPLETED_DIR / area).is_dir() and not (Path(roadmap) / ROADMAP_DIR / area).is_dir()


def sections(targets: Iterable[Targets], roadmap: Path) -> tuple[list[Section], list[str]]:
    """The items of `targets` as sections, one per key, and the keys left out: an item without a
    fingerprint and its rule, or a key two lists give different fingerprints."""
    found: dict[str, Section] = {}
    skipped: set[str] = set()
    for listed in targets:
        for item in listed.items():
            if item.fp is None or item.fp_rule is None:
                skipped.add(item.slug)
                continue
            finished = item.archived or archived(roadmap, item.area)
            section = Section(item.slug, item.area, shown(item.fp), item.fp_rule, finished, item, item.context)
            if found.setdefault(section.key, section) != section:
                skipped.add(section.key)
    return [s for key, s in found.items() if key not in skipped], sorted(skipped)


# --- assessments -----------------------------------------------------------------------------------


def parse_assessments(text: str, where: str) -> list[dict]:
    """The records of one `ASSESSMENTS.md`. The file's gate holds it to its format, so this reads the
    record headers only and refuses a header that is not a record."""
    out = []
    for m in _RECORD_RE.finditer(text):
        try:
            record = json.loads(m.group(1))
        except ValueError as error:
            raise AuditQueueError(f"{where}: an assessment header is not JSON ({error})") from None
        section = record.get("section") if isinstance(record, dict) else None
        if not (
            isinstance(section, dict)
            and isinstance(section.get("focus"), str)
            and isinstance(section.get("id"), str)
            and isinstance(record.get("id"), str)
            and isinstance(record.get("fp"), str)
            and _FP.fullmatch(record["fp"])
            and type(record.get("fp_rule")) is int
            and isinstance(record.get("revision"), str)
            and isinstance(record.get("evidence"), list)
        ):
            raise AuditQueueError(f"{where}: an assessment record lacks its section, id, fingerprint or revision")
        out.append(record)
    if len(out) != len(_HEADER_RE.findall(text)):
        raise AuditQueueError(f"{where}: an assessment header is not one line of JSON between its comment marks")
    return out


def read_assessments(roadmap: Path) -> list[dict]:
    """Every assessment record of the roadmap checkout, active and archived roadmaps alike."""
    out = []
    for top in (ROADMAP_DIR, COMPLETED_DIR):
        for path in sorted((Path(roadmap) / top).glob(f"*/{ASSESSMENTS_FILE}")):
            rel = path.relative_to(roadmap).as_posix()
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as error:
                raise AuditQueueError(f"{rel}: {error}") from None
            out += parse_assessments(text, rel)
    return out


def assessment_records_at(repository: Path, ref: str) -> list[dict]:
    """The assessment records in the tree of `ref` of a local repository: what an audit branch adds
    before it lands."""

    def git(*args):
        result = subprocess.run(["git", "-C", str(repository), *args], capture_output=True, text=True, timeout=120)
        if result.returncode:
            raise AuditQueueError(f"git {args[0]} {ref} in {repository}: {result.stderr.strip()[-300:]}")
        return result.stdout

    out = []
    for path in git("ls-tree", "-r", "--name-only", ref).splitlines():
        top, _, rest = path.partition("/")
        if top in (ROADMAP_DIR, COMPLETED_DIR) and rest.count("/") == 1 and rest.endswith("/" + ASSESSMENTS_FILE):
            out += parse_assessments(git("show", f"{ref}:{path}"), f"{ref}:{path}")
    return out


def _for_section(records: Iterable[dict], section: Section) -> list[dict]:
    return [r for r in records if r["section"] == {"focus": section.area, "id": section.key}]


def carried(section: Section, changes: Iterable[dict]) -> frozenset[tuple[int, str]]:
    """The texts (fingerprint rule and shown fingerprint) that the editorial changes among `changes`, the
    section's classification rows, carry to its current one, which is among them."""
    try:
        return _state().carried_texts(list(changes), (section.fp_rule, section.fp))
    except ValueError as error:
        raise AuditQueueError(f"{section.key}: its fingerprint changes are not consistent: {error}") from None


def at_current_text(section: Section, records: Iterable[dict], changes: Iterable[dict] = ()) -> list[dict]:
    """The assessments of `section` at its current text, oldest first. A conversion among `changes`, its
    classification rows, gives the same text's fingerprint under an earlier rule."""
    texts = carried(section, (c for c in changes if "from_rule" in c))
    found = [r for r in _for_section(records, section) if (r["fp_rule"], shown(r["fp"])) in texts]
    return sorted(found, key=lambda r: (str(r.get("at", "")), r["id"]))


def _assessment_row(record: dict) -> dict:
    return {
        "id": record["id"],
        "verdict": record.get("verdict"),
        "evidence": [{"kind": e.get("kind"), "ref": e.get("ref")} for e in record["evidence"] if isinstance(e, dict)],
        "revision": record["revision"],
        "fp": shown(record["fp"]),
        "fp_rule": record["fp_rule"],
        "independent": record.get("independent"),
        **({"context": record["context"]} if isinstance(record.get("context"), str) else {}),
    }


# --- fingerprint classifications -------------------------------------------------------------------


def read_classifications(roadmap: Path) -> tuple[list[dict], list[str]]:
    """The `[[section]]` entries of `goals/fingerprint-changes/*.toml` as classification rows, its
    `[[conversion]]` entries as editorial rows from one fingerprint rule to a later one, and where each `[[roadmap]]` entry is. A roadmap entry is bound to a set of changes by a digest alone,
    so the sections it covers cannot be read from it."""
    rows, bulk = [], []
    directory = Path(roadmap) / CHANGES_DIR
    for path in sorted(directory.glob("*.toml")) if directory.is_dir() else ():
        rel = path.relative_to(roadmap).as_posix()
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
            raise AuditQueueError(f"{rel}: {error}") from None
        for n, entry in enumerate(data.get("section", []), 1):
            if not (
                isinstance(entry, dict)
                and isinstance(entry.get("key"), str)
                and entry.get("kind") in ("editorial", "strengthened")
                and type(entry.get("fp_rule")) is int
                and all(isinstance(entry.get(f), str) and _FP.fullmatch(entry[f]) for f in ("from_fp", "to_fp"))
            ):
                raise AuditQueueError(f"{rel}: [[section]] #{n} is not a classification")
            rows.append(
                {
                    "id": f"{rel}#section{n}",
                    "key": entry["key"],
                    "kind": entry["kind"],
                    "from_fp": shown(entry["from_fp"]),
                    "to_fp": shown(entry["to_fp"]),
                    "fp_rule": entry["fp_rule"],
                }
            )
        for n, entry in enumerate(data.get("conversion", []), 1):
            if not (
                isinstance(entry, dict)
                and isinstance(entry.get("key"), str)
                and type(entry.get("from_rule")) is int
                and type(entry.get("to_rule")) is int
                and entry["from_rule"] < entry["to_rule"]
                and isinstance(entry.get("context"), str)
                and all(isinstance(entry.get(f), str) and _FP.fullmatch(entry[f]) for f in ("from_fp", "to_fp"))
            ):
                raise AuditQueueError(f"{rel}: [[conversion]] #{n} is not a conversion")
            rows.append(
                {
                    "id": f"{rel}#conversion{n}",
                    "key": entry["key"],
                    "kind": "editorial",
                    "from_rule": entry["from_rule"],
                    "from_fp": shown(entry["from_fp"]),
                    "to_rule": entry["to_rule"],
                    "to_fp": shown(entry["to_fp"]),
                    "context": entry["context"],
                }
            )
        bulk += [f"{rel}#roadmap{n}" for n, _ in enumerate(data.get("roadmap", []), 1)]
    return rows, bulk


# --- target landings -------------------------------------------------------------------------------


def read_landings(path: Path) -> dict:
    """A `tauceti-target-landings/v1` file: `{"schema", "base"?, "pulls": [row], "revisions"?}`, each
    row `{number, state (OPEN, MERGED or CLOSED), baseRefName, body, verified, source?, url?,
    revision?, merged_at?, reviewer?}`. `verified` is the caller's finding that the pull request
    landed on the base (`landing_facts`); `source` the repository it belongs to (`landing_source`);
    `revision` its landing commit; `merged_at` seconds since the epoch."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise AuditQueueError(f"landings {path}: {error}") from None
    if not isinstance(data, dict) or data.get("schema") != LANDINGS_SCHEMA or not isinstance(data.get("pulls"), list):
        raise AuditQueueError(f"landings {path}: not a {LANDINGS_SCHEMA} file with a pulls list")
    for row in data["pulls"]:
        if not (
            isinstance(row, dict)
            and type(row.get("number")) is int
            and row["number"] > 0
            and row.get("state") in ("OPEN", "MERGED", "CLOSED")
            and isinstance(row.get("body"), str)
            and type(row.get("verified")) is bool
            and isinstance(row.get("source", ""), str)
        ):
            raise AuditQueueError(
                f"landings {path}: a pull is not {{number, state, body, verified, ...}}: {row!r:.200}"
            )
    revisions = data.get("revisions", {})
    if not isinstance(revisions, dict):
        raise AuditQueueError(f"landings {path}: revisions must be a mapping")
    return data


def _source_at(url: str) -> str:
    parts = urlsplit(url)
    return (parts.netloc + parts.path.rstrip("/")).casefold()


def source_of(forge) -> str | None:
    """The repository a forge source object reads (`repository.url`, else GitHub's `repo`), or None
    when it names none."""
    url = getattr(getattr(forge, "repository", None), "url", None)
    if isinstance(url, str) and url:
        return _source_at(url)
    repo = getattr(forge, "repo", None)
    return f"{GITHUB_HOST}/{repo}".casefold() if isinstance(repo, str) and repo else None


def landing_source(row: dict) -> str:
    """The repository a landing row's pull request belongs to: its `source`, else the repository of
    its `url`, else the GitHub content repository, whose listings give rows without a URL."""
    if isinstance(row.get("source"), str) and row["source"]:
        return row["source"].casefold()
    url = row.get("url")
    if isinstance(url, str) and url:
        return _source_at(re.sub(r"/pulls?/[0-9]+/?$", "", url))
    return CONTENT_SOURCE


def commit_sources(value: str | None = None) -> dict[str, str]:
    """`{source: qualified repository}` for the repositories in TAUCETI_PROGRESS_COMMIT_SOURCES, each
    `forgejo:<origin>/<owner>/<name>@<native id>`, keyed by `landing_source`'s form and mapped to
    the canonical prefix of Progress's `PullSource.key` (owner and name in lower case)."""
    raw = os.environ.get(COMMIT_SOURCES_ENV, DEFAULT_COMMIT_SOURCES) if value is None else value
    out = {}
    for item in raw.split():
        m = _COMMIT_SOURCE.fullmatch(item)
        if m is None:
            raise AuditQueueError(f"{COMMIT_SOURCES_ENV}: {item!r} is not a qualified repository with its native ID")
        kind, origin, owner, name, native_id = m.groups()
        out[_source_at(f"{origin}/{owner}/{name}")] = f"{kind}:{origin}/{owner.lower()}/{name.lower()}@{native_id}"
    return out


def marker_ref(source: str, number: int) -> str | None:
    """The ref an assessment record cites the target marker of pull request `number` of `source` by,
    or None when no record can cite it: the number itself in the GitHub content repository, the
    qualified key (`forgejo:https://<origin>/<owner>/<name>@<id>#<n>`) in a repository that lands on
    its mainline (`commit_sources`), and nothing anywhere else, which the gate would not read."""
    if source == CONTENT_SOURCE:
        return str(number)
    prefix = commit_sources().get(source)
    return None if prefix is None else f"{prefix}#{number}"


def ref_number(source: str, ref: str) -> int | None:
    """The number of the pull request of `source` that marker ref `ref` names, or None when it names
    another repository's."""
    ref = str(ref)
    number = ref.rpartition("#")[2]
    return int(number) if number.isdigit() and marker_ref(source, int(number)) == ref else None


UNCITABLE = (
    "an assessment record cites a target marker only in the GitHub content repository or a repository "
    f"in {COMMIT_SOURCES_ENV}"
)


def left_out(sections: Iterable[Section], landings: Iterable[dict]) -> int:
    """How many landings, one per source and number, carry a target marker for one of `sections`
    and are left out of the marker evidence, since `marker_ref` gives them no ref."""
    keys = {(s.area, s.key) for s in sections}
    out = set()
    for row in landings:
        source = landing_source(row)
        if marker_ref(source, row["number"]) is None and any(k in keys for k, _ in _markers(row["body"])):
            out.add((source, row["number"]))
    return len(out)


def left_out_note(count: int) -> str:
    return f"{count} landing(s) outside the repositories an assessment can cite left out of the marker evidence ({UNCITABLE})"


def landing_facts(rows: Iterable[dict], source, known: dict | None = None) -> list[dict]:
    """Pull request rows as a forge source lists them (`open_prs`, `merged_prs`) as landing rows,
    verified as `targets.verified_landings` verifies them: a merged row is a landing, a queue closure
    is one when the source's queue proof proves it, and then carries the landing commit that proof
    established (`target_queue_landing`; a source with only `target_queue_landed` gives none). Proof
    is fetched only for rows with a marker. `known` maps a pull request number to a queue landing
    proven before (`{revision, merged_at?}`), taken without asking again: a landing does not move.
    Each row names the repository `source` reads as its `source`."""
    origin = source_of(source)
    out = []
    for row in rows:
        state, body = row.get("state"), row.get("body") or ""
        if state not in ("OPEN", "MERGED", "CLOSED") or type(row.get("number")) is not int:
            continue
        verified, proven = state == "MERGED", {}
        if state == "CLOSED" and any(True for _ in _markers(body)):
            verified, proven = _queue_landing(source, row, (known or {}).get(row["number"]))
        fact = {
            "number": row["number"],
            "state": state,
            "baseRefName": row.get("baseRefName"),
            "body": body,
            "verified": verified,
            "source": origin or landing_source(row),
        }
        for name in ("url", "revision", "merged_at", "reviewer"):
            if row.get(name) is not None:
                fact[name] = row[name]
            elif proven.get(name) is not None:
                fact[name] = proven[name]
        out.append(fact)
    return out


def _queue_landing(source, row: dict, known: dict | None) -> tuple[bool, dict]:
    if isinstance(known, dict) and isinstance(known.get("revision"), str) and _SHA40.fullmatch(known["revision"]):
        return True, known
    branch = row.get("baseRefName") or content_base()
    prover = getattr(source, "target_queue_landing", None)
    if prover is None:
        verifier = getattr(source, "target_queue_landed", None)
        return bool(verifier is not None and verifier(row["number"], branch)), {}
    landing = prover(row["number"], branch)
    if not isinstance(landing, dict):
        return False, {}
    proven = {}
    if isinstance(landing.get("revision"), str) and _SHA40.fullmatch(landing["revision"]):
        proven["revision"] = landing["revision"]
    from .github import _parse_iso8601

    if (at := _parse_iso8601(landing.get("at") if isinstance(landing.get("at"), str) else None)) is not None:
        proven["merged_at"] = at
    return True, proven


def _excused(item: TargetItem | None, source: str, row: dict) -> bool:
    """Whether the item's `partial:` clause names this pull request of `source`. A URL names the pull
    request it is the URL of (`ref_key`): the row's own, or for the GitHub content repository the one
    GitHub gives it, which its listings leave out. `#N`, the target list's form for a GitHub pull
    request, names number N of the GitHub content repository."""
    if item is None:
        return False
    if source == CONTENT_SOURCE and row["number"] in partial_prs(item):
        return True
    own = {ref_key(row["url"])} if row.get("url") else set()
    if source == CONTENT_SOURCE:
        own.add(ref_key(f"https://{GITHUB_HOST}/{TAUCETI}/pull/{row['number']}"))
    clauses = " ".join(c for c in item.meta if c.partition(":")[0].strip().lower() == "partial")
    return not own.isdisjoint(ref_key(u) for u in re.findall(r"https?://[^\s,;]+", clauses, re.I))


def _commit(value) -> str | None:
    """`value` if it is a full commit id: a pull request's marker may hold any JSON value there."""
    return value if isinstance(value, str) and _SHA40.fullmatch(value) else None


def _marker_rows(section: Section, inputs: Inputs, index: Index) -> list[tuple[dict, int | None, tuple]]:
    """The target markers for `section` among the landings, each with its landing time and the text it
    names (`Gathered.texts`). A landing with no `marker_ref` is left out, so its number never stands for
    another source's pull request, unless `inputs.every_landing` asks for it under a ref of its own that
    no record cites."""
    out = []
    for row, found in index.landings.get((section.area, section.key), ()):
        source = landing_source(row)
        ref = marker_ref(source, row["number"])
        if ref is None and inputs.every_landing:
            ref = f"{source}#{row['number']}"
        if ref is None:
            continue
        complete = [d for d in found if d.get("partial") is not True]
        basis = (complete or found)[0]
        marker = {
            "ref": ref,
            "partial": not complete or _excused(section.item, source, row),
        }
        if row["state"] == "OPEN":
            marker.update(landing="open", verified=False)
        elif row.get("baseRefName") == inputs.base and (row["state"] == "MERGED" or row["verified"]):
            marker.update(landing="merged", verified=row["verified"])
        else:
            marker.update(landing="closed", verified=False)
        fp, rule = basis.get("fp"), basis.get("fp_rule")
        if isinstance(fp, str) and _FP.fullmatch(fp) and type(rule) is int:
            marker.update(fp=shown(fp), fp_rule=rule)
            if isinstance(basis.get("ctx"), str) and basis["ctx"]:
                marker["context"] = basis["ctx"]
        if isinstance(row.get("reviewer"), str) and row["reviewer"]:
            marker["reviewer"] = row["reviewer"]
        if isinstance(row.get("revision"), str) and row["revision"]:
            marker["revision"] = row["revision"]
        merged_at = row.get("merged_at")
        text = (fp if "fp" in marker else None, _commit(basis.get("roadmap_sha")))
        out.append((marker, merged_at if type(merged_at) is int else None, text))
    return out


def landed_markers(section: Section, landings: Iterable[dict], base: str) -> list[tuple[str, str | None]]:
    """`(ref, landing commit or None)` for each verified landing whose target marker names `section`,
    partial or not and at whatever text."""
    inputs = Inputs(now=0, landings=list(landings), base=base)
    return [
        (m["ref"], m.get("revision"))
        for m, *_ in _marker_rows(section, inputs, Index(inputs))
        if m["landing"] == "merged" and m["verified"]
    ]


# --- declaration validity --------------------------------------------------------------------------

# A provider answers, for one section's assessments, the library's revision positions and the
# section's fingerprint classifications, whether the declarations each piece of evidence was judged by
# still say the same thing: evidence fact rows `{kind, ref, validity, checked_at}`, validity
# `current`, `changed` or `removed`, checked at the revision `checked_at`.
ValidityProvider = Callable[[Section, list[dict], dict[str, int], list[dict]], list[dict]]


@dataclass(frozen=True)
class Statements:
    commit: str
    hashes: dict[str, str]


def read_statements(path: Path) -> Statements:
    """A `tauceti-statements/v1` export (`statements.json.gz`): its `source_commit` and each
    declaration's `statement_sha256`. The export's own reader checks each hash against its statement;
    this one takes them as given."""
    try:
        data = json.loads(gzip.decompress(Path(path).read_bytes()))
    except (OSError, EOFError, zlib.error, ValueError) as error:
        raise AuditQueueError(f"statements {path}: {error}") from None
    if not isinstance(data, dict) or data.get("schema") != STATEMENTS_SCHEMA:
        raise AuditQueueError(f"statements {path}: not {STATEMENTS_SCHEMA}")
    commit, declarations = data.get("source_commit"), data.get("declarations")
    if not (isinstance(commit, str) and _SHA40.fullmatch(commit)) or not isinstance(declarations, dict):
        raise AuditQueueError(f"statements {path}: no source_commit or declarations")
    hashes = {}
    for name, info in declarations.items():
        digest = info.get("statement_sha256") if isinstance(info, dict) else None
        if not isinstance(digest, str):
            raise AuditQueueError(f"statements {path}: {name} has no statement_sha256")
        hashes[name] = digest
    return Statements(commit, hashes)


def baselines(confirming: list[dict], revisions: dict[str, int]) -> list[dict]:
    """The confirmations of one piece of evidence that stand as its baseline: those no other one is
    at a revision strictly after. A confirmation at a revision `revisions` does not place is one only
    while none is placed, since the state counts no confirmation it cannot place."""
    placed = [r for r in confirming if r["revision"] in revisions]
    if not placed:
        return confirming
    last = max(revisions[r["revision"]] for r in placed)
    return [r for r in placed if revisions[r["revision"]] == last]


class StatementsValidity:
    """Declaration validity from a statements export. Each piece of evidence is checked against its
    baseline (`baselines`), the latest in library order of the confirmations of it that judge the
    current text or one editorial changes carry to it (`section_state.carried_texts`), so a re-audit
    replaces what earlier ones recorded and a confirmation of another text, kept as history, decides
    nothing here: each TauCeti declaration a baseline relied on, with the `statement_sha256` it
    recorded, is looked up by name. A name the export lacks is `removed`, a
    different hash `changed`; the evidence takes the worst finding among its baseline's declarations,
    checked at the export's `source_commit`."""

    def __init__(self, statements: Statements):
        self.statements = statements

    def _validity(self, record: dict) -> str | None:
        relied = [
            d
            for d in record.get("declarations") or []
            if isinstance(d, dict) and d.get("in") == "TauCeti" and isinstance(d.get("statement_sha256"), str)
        ]
        if not relied:
            return None
        found = [self.statements.hashes.get(d["name"]) for d in relied]
        if any(h is None for h in found):
            return "removed"
        if any(h != d["statement_sha256"] for h, d in zip(found, relied, strict=True)):
            return "changed"
        return "current"

    def __call__(
        self, section: Section, assessments: list[dict], revisions: dict[str, int], classifications: list[dict]
    ) -> list[dict]:
        applicable = _state().carried_texts(classifications, (section.fp_rule, section.fp))
        confirming: dict[tuple, list[dict]] = {}
        for record in assessments:
            if record.get("verdict") != "confirms" or (record["fp_rule"], shown(record["fp"])) not in applicable:
                continue
            for e in record["evidence"]:
                if isinstance(e, dict):
                    confirming.setdefault((e.get("kind"), e.get("ref")), []).append(record)
        rows = []
        for (kind, ref), records in confirming.items():
            for record in baselines(records, revisions):
                validity = self._validity(record)
                if validity is not None:
                    rows.append({"kind": kind, "ref": ref, "validity": validity, "checked_at": self.statements.commit})
        return rows


# A second provider, for a declaration whose statement is unchanged while what it rests on changed,
# is passed beside StatementsValidity in `Inputs.validity`; none is built yet.


# --- library history -------------------------------------------------------------------------------


def content_positions(content: Path, ref: str = "HEAD") -> dict[str, int]:
    """`{commit: position}` along the first-parent history of `ref` in a content checkout, oldest 1.
    Revisions off that history are not placed, so they are compared with nothing."""
    result = subprocess.run(
        ["git", "-C", str(content), "rev-list", "--first-parent", ref], capture_output=True, text=True, timeout=300
    )
    if result.returncode:
        raise AuditQueueError(f"content {content} at {ref}: {result.stderr.strip()[-300:]}")
    commits = result.stdout.split()
    return {sha: len(commits) - n for n, sha in enumerate(commits)}


# --- the queue -------------------------------------------------------------------------------------


@dataclass
class Inputs:
    """Every record source, read once. `ledger` maps a credits.Pair to its chain; `landings` are
    landing rows; `revisions` places library commits; `now` decides credit windows."""

    now: float
    assessments: list[dict] = field(default_factory=list)
    classifications: list[dict] = field(default_factory=list)
    landings: list[dict] = field(default_factory=list)
    ledger: dict = field(default_factory=dict)
    revisions: dict[str, int] = field(default_factory=dict)
    validity: tuple[ValidityProvider, ...] = ()
    base: str = field(default_factory=content_base)
    every_landing: bool = False  # count landings no assessment record can cite (`_marker_rows`)


class Index:
    """The records of `inputs` by section, as they are when it is made."""

    def __init__(self, inputs: Inputs):
        self.landings: dict[tuple[str, str], list[tuple[dict, list[dict]]]] = {}
        for row in inputs.landings:
            found: dict[tuple[str, str], list[dict]] = {}
            for key, data in _markers(row["body"]):
                found.setdefault(key, []).append(data)
            for key, markers in found.items():
                self.landings.setdefault(key, []).append((row, markers))
        self.chains: dict[tuple[str, str], list[tuple]] = {}
        for pair, chain in sorted(inputs.ledger.items()):
            self.chains.setdefault((pair.area, pair.slug), []).append((pair, chain))
        self.assessments: dict[tuple[str, str], list[dict]] = {}
        for record in inputs.assessments:
            where = record["section"]
            self.assessments.setdefault((where["focus"], where["id"]), []).append(record)
        self.classifications: dict[str, list[dict]] = {}
        for row in inputs.classifications:
            self.classifications.setdefault(row["key"], []).append({k: v for k, v in row.items() if k != "key"})


@dataclass(frozen=True)
class Gathered:
    records: dict
    citable: list[dict]
    times: dict
    last_assessed: dict | None
    # The text each marker, credit, chain and assessment names, by `KIND:ID`: its fingerprint with every
    # digit given, which `records` cuts to those `shown`, and its roadmap commit; None for one not given.
    texts: dict[str, tuple[str | None, str | None]]


def gather(section: Section, inputs: Inputs, index: Index | None = None) -> Gathered:
    """The records about `section` in `effective`'s shape, the readable evidence an audit of it can
    cite, the age of each piece of evidence, and its latest assessment at its current text. `index`
    is the `Index` of `inputs`, made here when a caller judging one section gives none."""
    index = Index(inputs) if index is None else index
    where = (section.area, section.key)
    changes = index.classifications.get(section.key, [])
    counting = carried(section, changes)
    times: dict[str, int | None] = {}
    texts: dict[str, tuple[str | None, str | None]] = {}
    citable: list[dict] = []

    markers = []
    for marker, merged_at, text in _marker_rows(section, inputs, index):
        markers.append(marker)
        times["marker:" + marker["ref"]] = merged_at
        texts["marker:" + marker["ref"]] = text
        if marker["landing"] == "merged" and marker["verified"] and not marker["partial"]:
            citable.append({"kind": "marker", "ref": marker["ref"]})

    chains, facts = [], []
    for pair, chain in index.chains.get(where, ()):
        state = cr.pair_state(pair, chain.records, inputs.now)
        chains.append(
            {
                "id": pair.ref,
                "fp": shown(pair.fp),
                "fp_rule": pair.fp_rule,
                "state": state.state,
                **({} if state.window_spent is None else {"window_spent": state.window_spent}),
                "credits": [
                    {
                        "id": c.record.oid,
                        "state": c.state,
                        "confirmations": [r.oid for r in c.confirmed_by],
                        "withdrawals": [r.oid for r in c.withdrawn_by],
                    }
                    for c in state.credits
                ],
            }
        )
        made_at = {"credit:" + r.oid: _commit(r.data.get("roadmap_sha")) for r in chain.records if r.kind == "credit"}
        # The credits of a chain are for one text, so a commit any of them names has it.
        made_at["chain:" + pair.ref] = next(filter(None, made_at.values()), None)
        texts |= {name: (pair.fp, commit) for name, commit in made_at.items()}
        for c in state.credits:
            facts.append(
                {"kind": "credit", "ref": c.record.oid, "material_revision": c.record.data["content"]["revision"]}
            )
            times["credit:" + c.record.oid] = c.record.data["created_at"]
            if (pair.fp_rule, shown(pair.fp)) in counting and c.state != "withdrawn":
                citable.append({"kind": "credit", "ref": c.record.oid})

    own = index.assessments.get(where, [])
    texts |= {"assessment:" + r["id"]: (r["fp"], _commit(r.get("roadmap_commit"))) for r in own}
    for provider in inputs.validity:
        facts += provider(section, own, inputs.revisions, changes)
    # `effective` checks every position it is given, and a library history has tens of thousands.
    named = {r.get(f) for r in (*markers, *facts, *own) for f in ("revision", "material_revision", "checked_at")}
    records = {
        "markers": markers,
        "credit_chains": chains,
        "assessments": [_assessment_row(r) for r in own],
        "classifications": changes,
        "evidence": facts,
        "revisions": {r: inputs.revisions[r] for r in named if r in inputs.revisions},
    }
    at_text = at_current_text(section, own, changes)
    last = {"revision": at_text[-1]["revision"], "id": at_text[-1]["id"]} if at_text else None
    return Gathered(records, citable, times, last, texts)


def credit_states(section: Section, inputs: Inputs, index: Index | None = None) -> dict[cr.Pair, cr.PairState]:
    """The state of each of the section's credit pairs at its current text or one that editorial changes
    carry to it, under the one window those texts share (`credits.one_window`)."""
    index = Index(inputs) if index is None else index
    counting = carried(section, index.classifications.get(section.key, []))
    return cr.one_window(
        {
            pair: cr.pair_state(pair, chain.records, inputs.now)
            for pair, chain in index.chains.get((section.area, section.key), ())
            if (pair.fp_rule, shown(pair.fp)) in counting
        }
    )


def state_of(section: Section, inputs: Inputs, index: Index | None = None) -> tuple:
    """The section's effective state and what it was computed from (`gather`)."""
    try:
        got = gather(section, inputs, index)
        return _state().effective(section.spec(), got.records), got
    except ValueError as error:
        raise AuditQueueError(f"{section.key}: the records about it are not consistent: {error}") from None


def unconverted(section: Section, state, got: Gathered) -> list[str]:
    """The records that `effective` finds due as `unconverted-record` at `section`, one line each as
    TauCetiRoadmap's `convert_fingerprints.py` reads them: `KEY FP ROADMAP_COMMIT`, `-` for a commit a
    record lacks. FP has every digit the record gives, since the converter holds each to the text and
    keeps 12. Neither a converted record nor one that an assessment has judged is among them.

    `state` names only the first of its reasons, so `effective` is asked about each record of another
    rule alone, beside the assessments of the current text: the confirming ones, then the others, as
    the two together can be a conflict, which comes before `unconverted-record`."""
    if not state.due_for_audit:  # as any such record makes it
        return []
    rows, tools = got.records, _state()
    carried = tools.carried_texts(rows["classifications"], (section.fp_rule, section.fp))
    answers = [a for a in rows["assessments"] if (a["fp_rule"], a["fp"]) in carried]
    sides = [[a for a in answers if (a["verdict"] == "confirms") is confirms] for confirms in (True, False)]
    shared = {name: rows[name] for name in ("classifications", "evidence", "revisions")}

    def earlier(name: str) -> list[dict]:
        found = (r for r in rows[name] if r.get("fp_rule") not in (None, section.fp_rule))
        return [r for r in found if (r["fp_rule"], r["fp"]) not in carried]

    def due(assessments=(), **alone) -> set[str] | None:
        """The due evidence of these records that neither side judges; None when a side leaves none due."""
        left = []
        for side in sides:
            asked = tools.effective(section.spec(), {**shared, **alone, "assessments": [*assessments, *side]})
            if asked.reason != "unconverted-record":
                return None
            left.append(set(asked.due_evidence))
        return set.intersection(*left)

    out = {got.texts["marker:" + m["ref"]] for m in earlier("markers") if due(markers=[m])}
    for chain in earlier("credit_chains"):
        out |= {got.texts[key] for key in due(credit_chains=[chain]) or ()}
    # Whether a verdict is answered depends on when the evidence it names landed, not on its state.
    named = {
        "markers": [{**m, "landing": "closed"} for m in rows["markers"]],
        "credit_chains": [
            {**c, "state": "withdrawn", "credits": [{"id": x["id"], "state": "withdrawn"} for x in c["credits"]]}
            for c in rows["credit_chains"]
            if c["credits"]
        ],
    }
    for a in earlier("assessments"):
        # It is answered once each piece of its evidence is, by one assessment or by several.
        parts = [{**a, "evidence": part} for part in ([e] for e in a["evidence"])] or [a]
        if any(due([part], **named) is not None for part in parts):
            out.add(got.texts["assessment:" + a["id"]])
    return sorted(f"{section.key} {fp} {commit or '-'}" for fp, commit in out)


def unconverted_note(lines: list[str]) -> str:
    return (
        f"{len(lines)} record(s) of another fingerprint rule count for nothing until TauCetiRoadmap's "
        f"convert_fingerprints.py converts them or an audit judges them: {'; '.join(lines)}"
    )


def _ref_order(e: dict):
    ref = str(e["ref"])
    if e["kind"] != "marker":
        return (0, 0, ref)
    return (0, int(ref), "") if ref.isdigit() else (1, 0, ref)


def _ordered(evidence: list[dict], times: dict) -> list[dict]:
    return sorted(
        evidence, key=lambda e: (e["kind"] != "credit", times.get(f"{e['kind']}:{e['ref']}") or 0, _ref_order(e))
    )


def entry_for(section: Section, state, got: Gathered) -> tuple[dict, int | None]:
    """The queue entry for a due section, and the age of its oldest evidence (None when unknown).

    `evidence` is the state's `due_evidence` as `{kind, ref}`; a credit's ref is its record's commit,
    which is the id the credit chains were given. A `malformed-chain` entry names the unreadable
    chains (`chains`, their refs) and carries the section's readable evidence instead, since no
    assessment can cite a chain. Saved marks (`mark:`), which an assessment record cannot cite, are
    named in `marks`."""
    cited, chains, marks = [], [], []
    for key in state.due_evidence:
        kind, _, ref = key.partition(":")
        if kind in ("marker", "credit"):
            cited.append({"kind": kind, "ref": ref})
        elif kind == "chain":
            chains.append(ref)
        elif kind == "mark":
            marks.append(ref)
    if chains:
        cited += [e for e in got.citable if e not in cited]
    cited = _ordered(cited, got.times)
    if state.reason != "conflicting-assessments":
        # Only an assessment naming every disputed piece settles a dispute, so that set is never cut.
        cited = cited[:MAX_EVIDENCE]
    entry = {
        "key": section.key,
        "fp": section.fp,
        "fp_rule": section.fp_rule,
        "reason": state.reason,
        "evidence": cited,
    }
    if chains:
        entry["chains"] = sorted(chains)
    if marks:
        entry["marks"] = sorted(marks)
    if got.last_assessed is not None:
        entry["last_assessed"] = got.last_assessed
    ages = [got.times.get(f"{e['kind']}:{e['ref']}") for e in cited]
    return entry, (None if not ages or None in ages else min(ages))


def entries(chosen: Iterable[Section], inputs: Inputs, unread: list[str] | None = None) -> list[dict]:
    """The due sections of `chosen`, in queue order (see the module docstring). The records of another
    fingerprint rule that nothing converts are added to `unread` (`unconverted`)."""
    reasons = _state().REASONS
    index = Index(inputs)
    ranked = []
    for section in chosen:
        state, got = state_of(section, inputs, index)
        if not state.due_for_audit:
            continue
        if unread is not None:
            unread += unconverted(section, state, got)
        entry, oldest = entry_for(section, state, got)
        # Evidence of unknown age sorts as the oldest.
        ranked.append(((reasons.index(state.reason), -1 if oldest is None else oldest, section.key), entry))
    return [entry for _, entry in sorted(ranked, key=lambda pair: pair[0])]


def queue_file(due: list[dict], limit: int | None = None) -> dict:
    return {"schema": SCHEMA, "entries": due if limit is None else due[:limit]}


# --- the daily audit budget ------------------------------------------------------------------------


def _epoch(at) -> int | None:
    import calendar

    m = _AT.fullmatch(at) if isinstance(at, str) else None
    return calendar.timegm(tuple(int(g) for g in m.groups()) + (0, 0, 0)) if m else None


def audits_used(records: Iterable[dict], auditor: str, now: float) -> int:
    """How many assessments `auditor` recorded in the day before `now`, each record once however
    many branches carry it. An assessment's time is its record's `at`."""
    seen = set()
    for record in records:
        when = _epoch(record.get("at"))
        mine = isinstance(record.get("auditor"), str) and cr.same_account(record["auditor"], auditor)
        if mine and when is not None and now - DAY_S < when <= now:
            seen.add(record.get("id"))
    return len(seen)


def audits_remaining(limit: int, records: Iterable[dict], auditor: str, now: float) -> int:
    """Audits `auditor` may still start today under a daily `limit` (config.audits_per_day; 0 is none)."""
    return max(0, limit - audits_used(records, auditor, now)) if limit > 0 else 0
