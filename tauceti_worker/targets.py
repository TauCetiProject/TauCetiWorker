"""Operator target lists for roadmap authoring (`--roadmap-targets FILE`).

The file format and the selection rules are documented in docs/target-lists.md. What the rest of
the worker uses:

    load_targets(path)                 read and parse the file; Die when it is not a target list
    live_targets(targets, gh, others)  statuses overlaid from the open and merged pull request markers
                                       of `gh` and of the other sources a round sees; a list with
                                       fingerprints gets its statuses from goal_state.View instead
    inventory_keys(rows)               the items a multi-source round's open-PR inventory names
    candidates(targets, only, skip)    the eligible items, in the order a worker tries to claim them
    landed_pr(item, gh)                the merged pull request that completed an item, at any age
    open_pr(item, gh)                  an open pull request for an item that a bounded listing missed
    GitHubMarkerReads()                the GitHub repository's marked pull requests, for a round
                                       whose sources do not include GitHub
    render_assignment(targets, item)   the roadmap prompt's bullet assigning one item
    target_markers(item)               the item's complete and partial markers, one of which the
                                       pull request body must carry

`parse_targets`, `marker_keys`, `landed`, `overlay_live`, `eligible_items` and `eligible_areas`
are the pure pieces those are built from; none of them reads GitHub or the environment.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path
from urllib.parse import urlsplit

from .config import Die, NoEligibleTarget, NoProgress, SourceUnavailable, log
from .survey import TARGET_MARKER_RE

MARKER_RE = re.compile(r"<!--\s*tauceti-targets:v([^\s>]+)\s*-->")
VERSIONS = ("1", "2")
MARKER_TAG = "tauceti-target:v1"
MERGED_SEARCH = f'"{MARKER_TAG}" in:body'
MERGED_LIMIT = 200
# Items searched one by one per round for a landing older than the recent listing.
PREREQUISITE_SEARCHES = 40
# The largest area listing (UTF-8 bytes) the prompt carries whole.
ASSIGNMENT_LISTING_BYTES = 32_000
_ID_PHRASE = re.compile(r'"id":"(.*)"')
_ID_TERM = '\\"id\\":\\"{}\\"'
_AREA_RE = re.compile(r"[A-Za-z0-9_-]+")
_HEADING_RE = re.compile(r"^##\s+(.*?)\s*$")
_ITEM_RE = re.compile(r"^\s*-\s*\[([ xX~])\]\s*(.*?)\s*$")
_SLUG_RE = re.compile(r"`([^`]+)`")
_VALID_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_META_RE = re.compile(r"\(([^()]*)\)\s*$")
_FP_RULE_RE = re.compile(r"<!--\s*fingerprint-rule:\s*([0-9]+)\s*-->")
_FP_RE = re.compile(r"[0-9a-f]{12,64}")
_STATUS = {" ": "open", "~": "inflight", "x": "done", "X": "done"}
_BOX = {"open": "[ ]", "inflight": "[~]", "done": "[x]"}

Key = tuple[str, str]  # (area, slug): what a pull request's target marker names


class MergedPRs(list):
    """A merged-PR listing with explicit coverage before merged-state filtering."""

    def __init__(self, rows=(), *, complete=False):
        super().__init__(rows)
        self.complete = complete


@dataclass(frozen=True)
class TargetItem:
    area: str
    slug: str
    status: str  # "open" | "inflight" | "done"
    text: str
    needs: tuple[str, ...] = ()  # slugs, looked up across every area
    meta: tuple[str, ...] = ()  # the other `key: value` clauses, verbatim
    fp: str | None = None  # the section fingerprint of an `fp:` clause, under the file's `fp_rule`
    fp_rule: int | None = None
    held: bool = False  # a `held:` clause: the list's author keeps the item from being assigned
    credit: str | None = None  # the state of a credit for its section and fingerprint (credits.py)
    credit_problem: str = ""  # why a `malformed` chain cannot be read
    archived: bool = False  # `[x]` with an `archived` clause: its roadmap is under `Completed/`
    note: str = ""  # what its landed work amounts to, a key of STATE_NOTES (goal_state.py)
    context: str | None = None  # the digest of the text its section inherits, of a `ctx:` clause


@dataclass(frozen=True)
class Targets:
    preamble: str
    areas: dict[str, list[TargetItem]]  # areas and their items in file order
    version: int = 1  # the format its marker names; 2 saves no completion

    def items(self) -> Iterable[TargetItem]:
        return (it for items in self.areas.values() for it in items)

    @cached_property
    def _by_slug(self) -> dict[str, TargetItem]:
        index: dict[str, TargetItem] = {}
        for it in self.items():
            index.setdefault(it.slug, it)
        return index

    def find(self, slug: str) -> TargetItem | None:
        return self._by_slug.get(slug)


def _parse_item(line: str, area: str) -> TargetItem | None:
    m = _ITEM_RE.match(line)
    slug = _SLUG_RE.search(m.group(2)) if m else None
    if slug is None:
        return None
    text = m.group(2)[slug.end() :]
    sep = re.match(r"\s*[—–-]\s+", text)
    text = text[sep.end() :] if sep else text.strip()
    needs: tuple[str, ...] = ()
    saw_needs = False
    meta = []
    clauses = _META_RE.search(text)
    if clauses:
        text = text[: clauses.start()].rstrip()
        for clause in filter(None, (c.strip() for c in clauses.group(1).split(";"))):
            key, _, value = clause.partition(":")
            if key.strip().lower() != "needs":
                meta.append(clause)
            else:
                if saw_needs or not value.strip():
                    return None
                saw_needs = True
                if value.strip().lower() != "none":
                    needs = tuple(s.strip().strip("`").strip() for s in value.split(",") if s.strip("` \t"))
                    if not needs:
                        return None
    fp = next((v for k, v in _clauses(meta) if k == "fp" and _FP_RE.fullmatch(v)), None)
    context = next((v for k, v in _clauses(meta) if k == "ctx" and v), None)
    # Kept out of `meta`: a change of shared text changes neither the assignment nor what completes the item.
    meta = [clause for clause in meta if next(_clauses([clause]))[0] != "ctx"]
    held = any(k == "held" for k, _ in _clauses(meta))
    status = _STATUS[m.group(1)]
    archived = status == "done" and any(k == "archived" for k, _ in _clauses(meta))
    return TargetItem(
        area, slug.group(1).strip(), status, text, needs, tuple(meta), fp, held=held, archived=archived, context=context
    )


def _clauses(meta: Iterable[str]) -> Iterable[tuple[str, str]]:
    for clause in meta:
        key, _, value = clause.partition(":")
        yield key.strip().lower(), value.strip()


def parse_targets(text: str) -> Targets:
    """Parse and validate a target list before any task can be selected.

    IDs are unique across areas; unknown prerequisites and dependency cycles are errors rather
    than permission to author work whose prerequisites cannot be established. A format this worker
    does not know is an error too, since what its marks mean is unknown.
    """
    versions = set(MARKER_RE.findall(text))
    if not versions:
        raise Die("the file lacks the `<!-- tauceti-targets:v1 -->` marker (or `v2`), so it is not a target list")
    if len(versions) > 1:
        raise Die(f"target list: markers of several formats: {', '.join('v' + v for v in sorted(versions))}")
    (version,) = versions
    if version not in VERSIONS:
        raise Die(
            f"target list: format v{version} is not one this worker reads ({', '.join('v' + v for v in VERSIONS)}); "
            "update the worker"
        )
    preamble: list[str] = []
    areas: dict[str, list[TargetItem]] = {}
    area = None
    started = False
    bad = []
    for n, line in enumerate(text.splitlines(), 1):
        heading = _HEADING_RE.match(line)
        if heading:
            started = True
            area = heading.group(1) if _AREA_RE.fullmatch(heading.group(1)) else None
            if area is not None:
                areas.setdefault(area, [])
        elif not started:
            if not (MARKER_RE.search(line) or _FP_RULE_RE.search(line) or line.startswith("# ")):
                preamble.append(line.rstrip())
        elif area is not None and re.match(r"\s*-\s*\[", line):
            item = _parse_item(line, area)
            if item is None:
                bad.append(n)
            else:
                areas[area].append(item)
    rule = _FP_RULE_RE.search(text)
    if rule:
        areas = {a: [replace(it, fp_rule=int(rule.group(1))) for it in items] for a, items in areas.items()}
    targets = Targets("\n".join(preamble).strip(), areas, int(version))
    if bad:
        raise Die(f"target list: {len(bad)} malformed item line(s), first at line {bad[0]}")
    if targets.version == 2:
        _check_unsaved(targets)
    by_slug = {}
    for item in targets.items():
        if not _VALID_SLUG_RE.fullmatch(item.slug) or ".." in item.slug or item.slug.endswith((".", ".lock")):
            raise Die(f"target list: invalid slug {item.slug!r}")
        if item.slug in by_slug:
            raise Die(f"target list: duplicate slug {item.slug!r}; slugs must be unique across areas")
        by_slug[item.slug] = item
    undefined = {s for it in targets.items() for s in it.needs} - by_slug.keys()
    if undefined:
        raise Die(f"target list: `needs:` names undefined slug(s): {', '.join(sorted(undefined))}")
    # An iterative traversal also accepts large, valid lists without Python recursion limits.
    remaining = {slug: len(set(it.needs)) for slug, it in by_slug.items()}
    dependents: dict[str, list[str]] = {slug: [] for slug in by_slug}
    for slug, item in by_slug.items():
        for dep in set(item.needs):
            dependents[dep].append(slug)
    ready = [slug for slug, count in remaining.items() if count == 0]
    for slug in ready:
        for child in dependents[slug]:
            remaining[child] -= 1
            if remaining[child] == 0:
                ready.append(child)
    cyclic = [slug for slug, count in remaining.items() if count]
    if cyclic:
        raise Die(f"target list: dependency cycle blocks: {', '.join(cyclic)}")
    return targets


def _check_unsaved(targets: Targets) -> None:
    """Refuse a v2 list that saves completion or leaves a section without the fingerprint its evidence
    is matched by."""
    for item in targets.items():
        clauses = {key for key, _ in _clauses(item.meta)}
        if item.fp is None or item.fp_rule is None:
            why = "has no `fp:` clause, or the file no `fingerprint-rule` line"
        elif item.status == "done" and not item.archived:
            why = "is `[x]` without an `archived:` clause"
        elif item.status == "inflight" and not item.held:
            why = "is `[~]` without a `held:` clause"
        elif item.status == "open" and clauses & {"held", "archived"}:
            why = "is `[ ]` with a `held:` or `archived:` clause"
        elif "partial" in clauses:
            why = "has a `partial:` clause"
        else:
            continue
        raise Die(f"target list: {item.slug} {why}, which format v2 does not allow")


def load_targets(path: Path) -> Targets:
    try:
        return parse_targets(Path(path).read_text())
    except (OSError, UnicodeDecodeError, Die) as e:
        raise Die(f"roadmap targets: {path}: {getattr(e, 'strerror', None) or e}") from None


GOAL_DIR = "goals"
_GOAL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


def check_goal_name(name: str) -> str:
    """`name` when it can name a goal file (`goals/NAME-items.md`); Die otherwise."""
    if not _GOAL_RE.fullmatch(name):
        raise Die(f"goal {name!r}: a goal name is letters, digits, `_` and `-`, as in {GOAL_DIR}/NAME.toml")
    return name


def goal_items(roadmap: Path, name: str) -> Path:
    """The items file of goal `name` in the roadmap checkout at `roadmap`."""
    return Path(roadmap) / GOAL_DIR / f"{check_goal_name(name)}-items.md"


def load_goal(roadmap: Path, name: str) -> Targets:
    """Goal `name`'s items, read and validated like a target list. A file that is missing, unreadable
    or not a target list is a Die naming it, never an empty goal."""
    path = goal_items(roadmap, name)
    try:
        return parse_targets(path.read_text())
    except (OSError, UnicodeDecodeError, Die) as e:
        where = f"{GOAL_DIR}/{path.name}"
        raise Die(f"goal {name}: {where} in the roadmap checkout: {getattr(e, 'strerror', None) or e}") from None


def _markers(body: str) -> Iterator[tuple[Key, dict]]:
    """Each target marker of a pull request body whose `focus` and `id` are nonempty strings, with
    its (focus, id) key and its decoded fields."""
    for match in TARGET_MARKER_RE.finditer(body or ""):
        try:
            data = json.loads(match.group(1))
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        focus, ident = data.get("focus"), data.get("id")
        if isinstance(focus, str) and focus and isinstance(ident, str) and ident:
            yield (focus, ident), data


def marker_keys(body: str) -> tuple[set[Key], set[Key]]:
    """The (focus, id) pairs of a pull request body's target markers, and the subset whose marker
    says `"partial": true`: a part or a prerequisite of the item, which merging does not complete."""
    keys: set[Key] = set()
    partial: set[Key] = set()
    for key, data in _markers(body):
        keys.add(key)
        if data.get("partial") is True:
            partial.add(key)
    return keys, partial


def marker_bases(body: str) -> dict[Key, tuple[object, object]]:
    """The (fp, fp_rule) each complete marker of a body records for its key; (None, None) for a marker
    written without them."""
    bases: dict = {}
    for key, data in _markers(body):
        if data.get("partial") is not True:
            bases.setdefault(key, (data.get("fp"), data.get("fp_rule")))
    return bases


def basis_allows(item: TargetItem, basis: tuple[object, object]) -> bool:
    """Whether a complete marker with this basis may complete `item`. An item its list holds is
    completed only by a marker that records the item's own fingerprint under the same rule, the
    rule an integer on both sides: a marker with another, or with none, may be a reused slug's
    earlier landing, and a list without a rule line names no rule to match."""
    fp, rule = basis
    known = type(rule) is int and type(item.fp_rule) is int
    return not item.held or (known and fp is not None and fp == item.fp and rule == item.fp_rule)


def inventory_keys(rows: Iterable[dict]) -> set[Key]:
    """The (focus, id) pairs of a multi-source round's open-PR target inventory
    (`cross_source_targets`), whose `targets` are `work_target_keys` strings."""
    keys: set[Key] = set()
    for row in rows:
        for target in row.get("targets") or ():
            try:
                focus, ident = json.loads(target)
            except (TypeError, ValueError):
                continue
            if isinstance(focus, str) and isinstance(ident, str):
                keys.add((focus, ident))
    return keys


def partial_prs(item: TargetItem) -> set[int]:
    """The pull requests an item's `partial:` clause names; a merge of one never completes the item."""
    return {int(n) for clause in item.meta if _is_partial(clause) for n in re.findall(r"#(\d+)", clause)}


def _is_partial(clause: str) -> bool:
    return clause.partition(":")[0].strip().lower() == "partial"


def ref_key(ref: str) -> str:
    """What identifies a pull request reference: `#N` as written, a URL in any case and without a
    trailing slash, since a forge's owner and repository names are not case-sensitive."""
    if ref.startswith("#"):
        return ref
    parts = urlsplit(ref)
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{parts.path.rstrip('/').casefold()}"


def overlay_live(targets: Targets, inflight: set[Key], done: set[Key]) -> Targets:
    """The list with each item at its effective status: done if the file says so or its key is in
    `done`; else in flight if the file says so or its key is in `inflight`; else open."""

    def effective(it: TargetItem) -> str:
        if it.status == "done" or (it.area, it.slug) in done:
            return "done"
        return "inflight" if (it.area, it.slug) in inflight else it.status

    return replace(
        targets, areas={a: [replace(it, status=effective(it)) for it in items] for a, items in targets.areas.items()}
    )


CREDIT_NOTES = {
    "live": "credit: awaiting confirmation",
    "confirmed": "credit: confirmed",
    "malformed": "credit: record unreadable, held until repaired",
    "reported": "credit: this worker's account already reported it complete, awaiting confirmation",
}
STATE_NOTES = {
    "landed": "landed: awaiting review or assessment",
    "reopened": "assessed: what landed does not complete it",
    "earlier-text": "landed for an earlier text of the section",
    "unseen": "landed, as far as is known: the repository it landed in was not read",
}


def credited(targets: Targets) -> dict[str, list[str]]:
    """The slugs of the items each credit state applies to, for logs and status."""
    found: dict[str, list[str]] = {}
    for it in targets.items():
        if it.credit is not None:
            found.setdefault(it.credit, []).append(it.slug)
    return found


def content_base() -> str:
    """The branch the worker authors against (TAUCETI_BASE_BRANCH); a target lands only there."""
    return os.environ.get("TAUCETI_BASE_BRANCH", "main")


def landed(items: Iterable[TargetItem], merged: Iterable[dict]) -> dict[Key, int]:
    """The items a merged pull request among `merged` completes, each with that pull request: it
    merged into `content_base()` (its `baseRefName`; a row without one completes nothing), its
    marker names the item and is not partial, and the item's `partial:` clause does not name it.
    A row with a `url` (a Forgejo pull request) is named by that URL, any other by `#N`."""
    items = list(items)
    by_key = {(it.area, it.slug): it for it in items}
    excused = {(it.area, it.slug): partial_prs(it) for it in items}
    urls = {
        (it.area, it.slug): {
            ref_key(u) for u in re.findall(r"https?://[^\s,;]+", " ".join(c for c in it.meta if _is_partial(c)), re.I)
        }
        for it in items
    }
    done: dict[Key, int] = {}
    base = content_base()
    for d in merged:
        if d.get("state") == "CLOSED":
            continue  # An editable title alone is never evidence of completion.
        if d.get("baseRefName") != base:
            continue
        keys, partial = marker_keys(d.get("body"))
        bases = marker_bases(d.get("body"))
        for key in keys - partial:
            if key in by_key and not basis_allows(by_key[key], bases.get(key, (None, None))):
                continue
            if d.get("url"):
                named = ref_key(d["url"]) in urls.get(key, ())
            else:
                named = d.get("number") in excused.get(key, ())
            if key in excused and not named:
                done.setdefault(key, d.get("number"))
    return done


def verified_landings(items: Iterable[TargetItem], rows: Iterable[dict], source) -> dict[Key, int]:
    """Verify queue closures only when they could complete one of these targets.

    Recent history contains markers for unrelated roadmap work too. Fetching proof for every
    row would turn one bounded listing into hundreds of unnecessary authenticated reads.
    """
    items = list(items)
    by_key = {(it.area, it.slug): it for it in items if it.status != "done"}
    verified = []
    for row in rows:
        if row.get("state") != "CLOSED":
            verified.append(row)
            continue
        relevant = [by_key[key] for key in marker_keys(row.get("body"))[0] if key in by_key]
        promoted = {**row, "state": "MERGED"}
        if not relevant or not landed(relevant, [promoted]):
            continue
        verifier = getattr(source, "target_queue_landed", None)
        if verifier is not None and verifier(row.get("number"), content_base()):
            verified.append(promoted)
    return landed(items, verified)


PREREQUISITES_FILE = "target-prerequisites.json"
# Of each round's searches, those reserved for prerequisites that wait on others.
BLOCKED_SEARCHES = PREREQUISITE_SEARCHES // 4
# A remembered landing is searched again after this long, and dropped if the search no longer finds it.
REVALIDATE_S = 7 * 86400


def _fingerprint(item: TargetItem) -> str:
    """What a remembered search result depends on besides the source searched (which the record
    keeps beside it): the item's clauses (a `partial:` clause can excuse the landing, and its
    `fp:` and `held:` clauses decide which markers may complete it), the list's fingerprint rule,
    which those markers must also match (basis_allows), and the content branch."""
    text = json.dumps([item.area, item.slug, list(item.meta), item.fp_rule, content_base()], ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def source_key(source) -> str:
    """The repository a target-list source reads, as the prerequisite record names it: a native
    (Forgejo) source's qualified repository key, any other `github:` and its GitHub `repo`."""
    if getattr(source, "direct_source", False) is True:
        return str(source.repository.key)
    return "github:" + str(getattr(source, "repo", None) or "").casefold()


class PrerequisiteMemory:
    """Per-worker record of the prerequisite searches of earlier rounds (`memory` of live_targets):
    when each item was last searched on each source, and the landings found, each with the source
    that showed it (`source_key`). `sources` are the keys of the sources this round searches: a
    search counts only on them, and a landing only while its source is one of them, so a source
    turned off (TAUCETI_ROADMAP_TARGETS_GITHUB=0) or no longer seen leaves its landings aside
    until it is back. An entry counts only while its item's fingerprint is unchanged; an unreadable
    file is an empty memory and an unwritable one leaves the round as it would be without it."""

    def __init__(self, path: Path | None, now: float, sources: Iterable[str] = ()):
        self.path, self.now, self.sources = path, now, tuple(sources)
        self.searched: dict[str, tuple[str, dict[str, float]]] = {}  # id -> (fingerprint, {source: time})
        self.landed: dict[str, dict] = {}
        if path is None:
            return
        try:
            data = json.loads(Path(path).read_text())
            searched = {
                str(k): (str(v[0]), {str(s): float(at) for s, at in v[1].items()})
                for k, v in data.get("searched", {}).items()
            }
            landed = {
                str(k): {"print": str(v["print"]), "source": str(v["source"]), "pr": v.get("pr"), "at": float(v["at"])}
                for k, v in data.get("landed", {}).items()
            }
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError) as e:
            log(f"target list: ignoring the unreadable prerequisite record {Path(path).name} ({e})")
            return
        self.searched, self.landed = searched, landed

    @staticmethod
    def _id(item: TargetItem) -> str:
        return f"{item.area}/{item.slug}"

    def last_searched(self, item: TargetItem) -> float:
        """When the item was last searched on all of this round's sources; 0 if one never was."""
        fp, at = self.searched.get(self._id(item), ("", {}))
        return min((at.get(s, 0.0) for s in self.sources), default=0.0) if fp == _fingerprint(item) else 0.0

    def remembered(self, item: TargetItem) -> dict | None:
        entry = self.landed.get(self._id(item))
        held = entry is not None and entry["print"] == _fingerprint(item) and entry["source"] in self.sources
        return entry if held else None

    def stale(self, item: TargetItem) -> bool:
        entry = self.remembered(item)
        return entry is not None and self.now - entry["at"] >= REVALIDATE_S

    def record(self, item: TargetItem, pr, source: str | None = None) -> None:
        """This round's search of `item` on its sources: the landing `pr` that `source` showed, or
        None, which drops a recorded landing of one of them but keeps another source's."""
        ident, fp = self._id(item), _fingerprint(item)
        old, at = self.searched.get(ident, ("", {}))
        self.searched[ident] = (fp, {**(at if old == fp else {}), **dict.fromkeys(self.sources, self.now)})
        if pr is not None:
            self.landed[ident] = {"print": fp, "source": source, "pr": pr, "at": self.now}
        elif self.landed.get(ident, {}).get("source") in self.sources:
            del self.landed[ident]

    def save(self, targets: Targets) -> None:
        if self.path is None:
            return
        from .runtime_status import atomic_json

        listed = {self._id(it) for it in targets.items()}
        value = {
            "searched": {k: list(v) for k, v in self.searched.items() if k in listed},
            "landed": {k: v for k, v in self.landed.items() if k in listed},
        }
        try:
            atomic_json(Path(self.path), value)
        except OSError as e:
            log(f"target list: cannot record the prerequisite searches ({e})")


def live_targets(targets: Targets, gh, others: Iterable = (), memory: Path | None = None) -> Targets:
    """`overlay_live` from the pull requests of `gh` and of each source in `others` (GitHub or
    Forgejo): an open one whose marker names an item puts it in flight, a merged one that completes
    it (`landed`) makes it done. Missing prerequisite completions are also searched by item, so an
    old landing still unlocks its children after it leaves the recent listing: at most
    PREREQUISITE_SEARCHES items a round, BLOCKED_SEARCHES of them kept for those that wait on
    others, least recently searched first in each group. `memory` (a JSON file, PrerequisiteMemory)
    carries the search times and the landings found from round to round, each bound to the source
    searched, so a landing counts only while that source is one of the round's; without it the order
    within a group is random. Raises GitHubError or SourceUnavailable when a required source read
    fails."""
    inflight: set[Key] = set()
    done: set[Key] = set()
    sources = (gh, *others)
    incomplete = []
    for source in sources:
        rows = source.open_prs()
        if rows is None:
            raise SourceUnavailable("open pull requests are unavailable for the target list")
        for d in rows:
            inflight |= marker_keys(d.get("body"))[0]
        recent = source.merged_prs(f"{MERGED_SEARCH} base:{content_base()} sort:updated-desc", limit=MERGED_LIMIT)
        done |= set(verified_landings(targets.items(), recent, source))
        if not getattr(recent, "complete", False):
            incomplete.append(source)
    # Resolve dependencies BEFORE eligibility, rather than only searching already eligible
    # candidates. Otherwise an old completed parent stays open and its children remain blocked.
    live = overlay_live(targets, inflight, done)
    if not incomplete:
        return live
    keyed = [(source_key(source), source) for source in incomplete]
    seen = PrerequisiteMemory(memory, time.time(), [k for k, _ in keyed])
    recalled = {(it.area, it.slug) for it in live.items() if it.status != "done" and seen.remembered(it)}
    live = overlay_live(targets, inflight, done | recalled)
    needed = {slug for item in live.items() if item.status == "open" for slug in item.needs}
    # An expired recalled landing is searched again whether or not anything still needs it: until
    # then it keeps the item done, so it could otherwise stay done forever once its dependents go.
    pending = [
        item
        for item in live.items()
        if (item.area, item.slug) not in done
        and (
            (item.slug in needed and item.status != "done") or ((item.area, item.slug) in recalled and seen.stale(item))
        )
    ]
    random.shuffle(pending)
    pending.sort(key=seen.last_searched)

    def waits(item: TargetItem) -> bool:
        return any((dep := live.find(slug)) is None or dep.status != "done" for slug in item.needs)

    ready = [item for item in pending if not waits(item)]
    blocked = [item for item in pending if waits(item)]
    share = min(len(blocked), max(BLOCKED_SEARCHES, PREREQUISITE_SEARCHES - len(ready)))
    chosen = [*ready[: PREREQUISITE_SEARCHES - share], *blocked[:share]]
    if len(pending) > PREREQUISITE_SEARCHES:
        log(
            f"target list: {len(pending)} unresolved prerequisite(s) are missing from the recent landings; "
            f"searching {PREREQUISITE_SEARCHES} this round. Ticking `[x]` in the file avoids these searches."
        )
    try:
        for item in chosen:
            key = (item.area, item.slug)
            pr, by = next(((n, k) for k, source in keyed if (n := landed_pr(item, source)) is not None), (None, None))
            seen.record(item, pr, by)
            if pr is None:
                recalled.discard(key)
            else:
                done.add(key)
    finally:
        seen.save(targets)
    return overlay_live(targets, inflight, done | recalled)


def search_phrases(search: str) -> list[str]:
    """The quoted phrases of a GitHub-style search, unescaped; what a body must contain to match."""
    return [p.replace('\\"', '"') for p in re.findall(r'"((?:[^"\\]|\\.)*)"', search)]


def search_id(phrases: list[str]) -> str | None:
    """The slug of an `"id":"<slug>"` phrase, as `landed_pr` searches for one item."""
    return next((m[1] for p in phrases if (m := _ID_PHRASE.fullmatch(p))), None)


def body_matches(body: str, phrases: list[str]) -> bool:
    """Whether a body satisfies a search's phrases: an `"id":"<slug>"` phrase by a parsed marker
    with that id, whatever its JSON spacing, any other phrase as a substring."""
    ident = search_id(phrases)
    if ident is not None and ident not in {i for _, i in marker_keys(body)[0]}:
        return False
    return all(p in body for p in phrases if not _ID_PHRASE.fullmatch(p))


def github_history_enabled() -> bool:
    """TAUCETI_ROADMAP_TARGETS_GITHUB: whether a round with no GitHub source still reads the GitHub
    content repository's marked pull requests (`GitHubMarkerReads`). On unless set to 0."""
    return os.environ.get("TAUCETI_ROADMAP_TARGETS_GITHUB", "1").strip().lower() not in ("0", "false", "no", "off")


class GitHubMarkerReads:
    """A source for `live_targets`, `landed_pr` and `open_pr` made of the GitHub content
    repository's marker-bearing pull requests, for a round whose sources do not include GitHub (a
    list carried over from GitHub). One listing (`GitHub.target_marker_prs`) serves the open and
    merged sides. While that listing is full, and so may not reach back far enough, each candidate
    it does not settle gets one search of its own, in any state. A failed read is logged and counts
    as no pull requests, which leaves the list's own marks; `unreadable` then says so, and `unproved`
    names the pull requests whose queue proof could not be read."""

    def __init__(self, gh=None):
        from .github import GitHub

        self.gh = gh if gh is not None else GitHub()
        self.unreadable = False
        self.unproved: set[int] = set()
        self._rows: list[dict] | None = None
        self._items: dict[str, list[dict]] = {}

    @property
    def repo(self) -> str | None:
        """The GitHub repository read, which names this source in the prerequisite record."""
        return getattr(self.gh, "repo", None)

    def _read(self, fetch):
        from .config import GitHubUnavailable
        from .github import GitHubError
        from .worker_sources import shared_github_environment

        try:
            with shared_github_environment():
                return fetch()
        except (GitHubError, GitHubUnavailable, SourceUnavailable, OSError, ValueError) as e:
            self.unreadable = True
            log(f"target list: GitHub pull requests unreadable ({e}); using the list's own marks for them")
            return []

    def _listing(self) -> list[dict]:
        if self._rows is None:
            self._rows = self._read(lambda: self.gh.target_marker_prs(limit=MERGED_LIMIT))
        return self._rows

    def _beyond(self, search: str, state: str) -> list[dict]:
        phrases = search_phrases(search)
        ident = search_id(phrases)
        if ident is None or len(self._listing()) < MERGED_LIMIT:
            return []
        # A completion counts only on the base branch; an open pull request holds its item on any.
        term = '"' + _ID_TERM.format(ident) + ('" is:open' if state == "OPEN" else f'" base:{content_base()}')
        if term not in self._items:
            self._items[term] = self._read(lambda: self.gh.target_marker_prs(limit=30, search=term))
        return [
            d
            for d in self._items[term]
            if (
                d.get("state") == state
                or (
                    state == "MERGED"
                    and d.get("state") == "CLOSED"
                    and str(d.get("title") or "").startswith("[Merged by Bors] - ")
                )
            )
            and body_matches(d.get("body") or "", phrases)
        ]

    def open_prs(self) -> list[dict]:
        return [d for d in self._listing() if d.get("state") == "OPEN"]

    def merged_prs(self, search: str, *, limit: int = MERGED_LIMIT) -> list[dict]:
        phrases = search_phrases(search)
        rows = [
            d
            for d in self._listing()
            if d.get("state") == "MERGED"
            or (d.get("state") == "CLOSED" and str(d.get("title") or "").startswith("[Merged by Bors] - "))
        ]
        return MergedPRs(
            [d for d in rows if body_matches(d.get("body") or "", phrases)][:limit],
            complete=len(self._listing()) < MERGED_LIMIT,
        )

    def merged_beyond_listing(self, search: str, *, limit: int) -> list[dict]:
        return self._beyond(search, "MERGED")[:limit]

    def open_beyond_listing(self, search: str) -> list[dict]:
        return self._beyond(search, "OPEN")

    def target_queue_landed(self, number, branch):
        read = self._read(lambda: [self.gh.target_queue_landed(number, branch)])
        if not read:
            self.unproved.add(number)
        return bool(read and read[0])

    def target_queue_landing(self, number, branch):
        read = self._read(lambda: [self.gh.target_queue_landing(number, branch)])
        if not read:
            self.unproved.add(number)
        return read[0] if read else None


def _item_search(item: TargetItem) -> str:
    return '"' + _ID_TERM.format(item.slug.replace('"', "")) + f'" {MERGED_SEARCH} base:{content_base()}'


def landed_pr(item: TargetItem, gh) -> int | None:
    """The merged pull request that completed `item`, however long ago: one search for its id
    among the closed pull requests that carry a marker, then, when that does not settle it and the
    source can look further (`merged_beyond_listing`), that. Raises GitHubError when it fails."""
    key, search = (item.area, item.slug), _item_search(item)
    found = verified_landings([item], gh.merged_prs(search, limit=30), gh).get(key)
    beyond = getattr(gh, "merged_beyond_listing", None)
    if found is None and beyond is not None:
        found = verified_landings([item], beyond(search, limit=30), gh).get(key)
    return found


def open_beyond(item: TargetItem, gh) -> list[dict]:
    """The open pull requests for `item`, against any branch, that the source's open listing may not
    have held (`open_beyond_listing`); none when the source's open listing is complete."""
    beyond = getattr(gh, "open_beyond_listing", None)
    search = '"' + _ID_TERM.format(item.slug.replace('"', "")) + f'" {MERGED_SEARCH}'
    rows = beyond(search) if beyond is not None else []
    return [d for d in rows if (item.area, item.slug) in marker_keys(d.get("body"))[0]]


def open_pr(item: TargetItem, gh) -> int | None:
    """The first of `open_beyond`, or None."""
    return next((d.get("number") for d in open_beyond(item, gh)), None)


def eligible_items(targets: Targets, area: str) -> list[TargetItem]:
    """The area's open items whose every prerequisite is known and done, in file order."""

    def met(slug: str) -> bool:
        dep = targets.find(slug)
        return dep is not None and dep.status == "done"

    return [it for it in targets.areas.get(area, []) if it.status == "open" and all(map(met, it.needs))]


def eligible_areas(targets: Targets) -> list[str]:
    return [a for a in targets.areas if eligible_items(targets, a)]


def describe_targets(targets: Targets) -> dict:
    """Offline, versioned parse/summary contract shared with Fleet; no forge or credential reads."""
    items = list(targets.items())
    eligible = {it.slug for area in targets.areas for it in eligible_items(targets, area)}
    return {
        "schema": "tauceti-target-list/v1",
        "format": targets.version,
        "preamble": targets.preamble,
        "areas": list(targets.areas),
        "items": [
            {
                "area": it.area,
                "slug": it.slug,
                "status": it.status,
                "text": it.text,
                "needs": list(it.needs),
                "meta": list(it.meta),
            }
            for it in items
        ],
        "summary": {
            "total": len(items),
            "done": sum(it.status == "done" for it in items),
            "inflight": sum(it.status == "inflight" for it in items),
            "eligible": len(eligible),
            "blocked": sum(it.status == "open" and it.slug not in eligible for it in items),
        },
    }


def candidates(
    targets: Targets, only: str, skip: Iterable[str], within: Iterable[str] | None = None
) -> list[TargetItem]:
    """The eligible items in claim order. `only` is the round's roadmap area, or `auto`, `any` or
    empty for none: a pinned area is taken alone, even when `skip` names it; otherwise every area
    outside `skip`, shuffled so that workers started together spread out, in file order within an
    area. `within`, for an umbrella (docs/umbrellas.md), keeps only those of the umbrella's areas that
    are roadmap areas now, which are then taken like all areas; `only` is the umbrella's name.
    NoEligibleTarget, saying why, when the list offers nothing; plain NoProgress, naming each chain's
    problem, when it offers nothing and a credit chain that cannot be read holds an item in scope or
    a prerequisite such an item still needs, in whatever area, since what may be authored is then unknown."""
    pinned = within is None and only not in ("auto", "any", "")
    within = None if within is None else set(within)

    def scoped(area):
        return area == only if pinned else within is None or area in within

    eligible = [a for a in eligible_areas(targets) if scoped(a)]
    areas = [a for a in eligible if pinned or a not in skip]
    if areas:
        random.shuffle(areas)
        return [it for a in areas for it in eligible_items(targets, a)]
    waiting = sum(it.status == "open" for it in targets.items() if scoped(it.area))
    outside = [] if within is None else [a for a in eligible_areas(targets) if a not in within]
    held = sum(it.status == "inflight" and it.credit == "live" for it in targets.items() if scoped(it.area))
    relevant: set[tuple[str, str]] = set()
    pending = [
        it for it in targets.items() if it.status != "done" and scoped(it.area) and (pinned or it.area not in skip)
    ]
    while pending:
        it = pending.pop()
        if (it.area, it.slug) not in relevant:
            relevant.add((it.area, it.slug))
            pending += [dep for dep in map(targets.find, it.needs) if dep is not None and dep.status != "done"]
    broken = [it for it in targets.items() if it.credit == "malformed" and (it.area, it.slug) in relevant]
    if eligible and not pinned:
        why = f"every area with an eligible item is in --roadmap-skip: {', '.join(eligible)}"
    elif waiting:
        why = f"{waiting} open item(s) wait on needs that have not landed"
    elif outside:
        why = f"its eligible items are only in areas outside {only}'s current roadmap areas: {', '.join(outside)}"
    else:
        why = "no open items"
    if held:
        why += f"; {held} item(s) held by a credit awaiting confirmation"
    landed = sum(it.status == "inflight" and it.note == "landed" for it in targets.items() if scoped(it.area))
    if landed:
        why += f"; {landed} item(s) held by landed work awaiting review or assessment"
    reported = sum(it.credit == "reported" for it in targets.items() if scoped(it.area))
    if reported:
        why += f"; {reported} item(s) this worker's account already reported complete"
    named = only not in ("auto", "any", "")
    if broken:
        problems = "; ".join(f"{it.area}/{it.slug}: {it.credit_problem}" for it in broken[:5])
        raise NoProgress(
            f"roadmap: the target list offers nothing to author{f' in {only}' if named else ''} ({why}), and "
            f"{len(broken)} item(s) are held by a credit chain that cannot be read: {problems}"
            f"{' …' if len(broken) > 5 else ''}"
        )
    raise NoEligibleTarget(f"roadmap: the target list offers nothing to author{f' in {only}' if named else ''} ({why})")


def render_item(targets: Targets, item: TargetItem) -> str:
    """One item as the prompt shows it, each prerequisite with its current status (`[?]` when the
    file does not define it)."""
    needs = []
    for slug in item.needs:
        dep = targets.find(slug)
        needs.append(f"`{slug}` {_BOX[dep.status] if dep else '[?]'}")
    clauses = [*item.meta, "needs: " + (", ".join(needs) or "none")]
    if item.credit in CREDIT_NOTES:
        clauses.append(CREDIT_NOTES[item.credit])
    if item.note in STATE_NOTES:
        clauses.append(STATE_NOTES[item.note])
    return f"- {_BOX[item.status]} `{item.slug}` — {item.text} ({'; '.join(clauses)})"


def target_markers(item: TargetItem, roadmap_sha: str = "") -> tuple[str, str]:
    """The item's complete marker and its `"partial":true` marker. Joined by a newline as
    TAUCETI_TARGET_MARKER, they make gh-safe-pr-create refuse a body that carries neither. When the
    list gives the item a fingerprint, the markers also record it, its rule, `ctx`, the digest of the
    text the section inherits when the list gives one, and `roadmap_sha`, the roadmap checkout's commit
    the author is given."""
    fields: dict[str, object] = {"focus": item.area, "id": item.slug}
    if item.fp is not None:
        fields["fp"] = item.fp
        if item.fp_rule is not None:
            fields["fp_rule"] = item.fp_rule
        if item.context is not None:
            fields["ctx"] = item.context
        if roadmap_sha:
            fields["roadmap_sha"] = roadmap_sha
    ident = json.dumps(fields, separators=(",", ":"), ensure_ascii=False)[:-1]
    return f"<!--tauceti-target:v1 {ident}}}-->", f'<!--tauceti-target:v1 {ident},"partial":true}}-->'


def _assignment_listing(targets: Targets, item: TargetItem) -> tuple[list[str], str]:
    """The entries the prompt shows for `item`, and the sentence that introduces them: its whole
    area while that fits ASSIGNMENT_LISTING_BYTES, otherwise the item and the entries it needs, and
    the item alone when those do not fit either."""

    def size(lines: list[str]) -> int:
        return sum(len(line.encode()) + 1 for line in lines)

    area = targets.areas.get(item.area, [])
    whole = [render_item(targets, it) for it in area]
    if size(whole) <= ASSIGNMENT_LISTING_BYTES:
        return whole, f"The list's entries for `{item.area}` follow"
    own = render_item(targets, item)
    needs = [render_item(targets, dep) for slug in dict.fromkeys(item.needs) if (dep := targets.find(slug))]
    if needs and size([own, *needs]) <= ASSIGNMENT_LISTING_BYTES:
        return [
            own,
            *needs,
        ], f"The entry for `{item.slug}` and the entries it needs follow, out of {len(area)} for `{item.area}`"
    return [own], f"The entry for `{item.slug}` follows, out of {len(area)} for `{item.area}`"


REOPENED = {
    "reopened": (
        "  - A pull request already landed for `{slug}`, and an assessment in the roadmap checkout "
        "(`{area}/ASSESSMENTS.md`, under the section's id) found that what landed does not complete it. "
        "That landing is no reason to stop: author what the assessment says is missing.\n"
    ),
    "earlier-text": (
        "  - A pull request already landed for `{slug}` as an earlier text of the roadmap stated it, and no "
        "record carries that landing to the current text. That landing is no reason to stop: author what the "
        "current text asks for and the library lacks.\n"
    ),
}


def render_assignment(targets: Targets, item: TargetItem, roadmap_sha: str = "", finding: str = "") -> str:
    """The bullet that opens the roadmap prompt's "Choose a target" section under a target list.
    `finding` is the agent's path for a finding that the item is already in the library
    (credit_findings), offered only for an item with a fingerprint."""
    area, slug = item.area, item.slug
    marker, partial = target_markers(item, roadmap_sha)
    if finding and item.fp is not None and item.fp_rule is not None:
        from .credit_findings import prompt_text

        finding = prompt_text(finding, slug)
    else:
        finding = ""
    reopened = REOPENED.get(item.note, "").format(area=area, slug=slug)
    block, shown = _assignment_listing(targets, item)
    if targets.preamble:
        block = [*targets.preamble.splitlines(), "", *block]
    listing = "\n".join(f"  {line}".rstrip() for line in block)
    return f"""\
- **Your target is assigned: `{slug}` in `{area}`.** This worker authors from an operator's target list: milestones on the path to one goal, with the order they depend on each other. It chose `{slug}` for this round and made the claim `author/{area}/{slug}` before starting you. This replaces your own choice of target in the bullets below; the rest of this prompt applies unchanged.
  - Author `{slug}`, or a prerequisite inside `{area}` that it cannot land without. Do not take another item of the list, and do not switch to another roadmap. If an open or merged PR already covers the target, if it appears among the claimed targets below, or if it waits on work that has not landed, stop without a PR and say which.
{reopened}{finding}  - Skip the `claim.sh acquire` step below, and use `{slug}` as the `<slug>`. The PR body carries exactly `{marker}` when the PR completes the target, and `{partial}` when it lands only a part or a prerequisite of it: a merged marker without `"partial":true` tells every worker on the list that the target is done.
  - {shown}, with the operator's note on the list above them when there is one. `[ ]` is open, `[~]` in flight and `[x]` landed, as of this round; `needs:` names the items an entry waits on, and one marked `[?]` is not in the list.
  ```
{listing}
  ```
"""
