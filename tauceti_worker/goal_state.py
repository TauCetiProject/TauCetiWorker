"""The state of a goal's sections when a round takes work from its list.

A list whose items carry fingerprints gets each item's status from
`tauceti_tools.section_state.effective`, computed from the same records the audit queue reads
(audit_queue.gather): target markers of pull requests, credits, assessments and fingerprint
classifications. docs/target-lists.md#sections-with-fingerprints has the rules.

    fingerprinted(targets)          whether a list is read this way
    read(targets, roadmap, ...)     a View from the credit store and the roadmap checkout
    View.observe(sources)           the forges' pull requests, added to it
    View.targets()                  the list with each item at its effective status
    View.settle(item)               search an item's own pull requests; why it is not to be taken, or None
    library_history(cfg)            positions and landing commits of the content repository

A record that cannot be read raises (AuditQueueError, StoreUnavailable, GitHubError or
SourceUnavailable). A record that was not found only leaves a section less complete than it is, so
it never unlocks work.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import audit_queue as aq
from . import credits as cr
from .config import SourceUnavailable, log
from .survey import TARGET_MARKER_RE
from .targets import (
    MERGED_LIMIT,
    MERGED_SEARCH,
    PREREQUISITE_SEARCHES,
    REVALIDATE_S,
    TargetItem,
    Targets,
    _item_search,
    _markers,
    content_base,
    landed,
    open_beyond,
)

LANDINGS_FILE = "goal-landings.json"
# A search that did not complete its item is repeated after this long.
SEARCH_AGAIN_S = 86400
JUDGING = ("confirms", "rejects", "incomplete")

Key = tuple[str, str]
Source = tuple[str, int]  # (landing source, pull request number)


def fingerprinted(targets: Targets) -> bool:
    return any(cr.Pair.of(item) is not None for item in targets.items())


# --- the content repository's history --------------------------------------------------------------


@dataclass(frozen=True)
class History:
    positions: dict[str, int] = field(default_factory=dict)
    landings: dict[Source, str | None] = field(default_factory=dict)  # None: several commits claim it


_SOURCE_PR = re.compile(r"Source-PR:[ \t]*(?:[a-z]+:)?(https?://)?(\S+?)(?:@\d+)?#(\d+)\s*", re.I)
_SUBJECT_PR = re.compile(r"\(#(\d+)\)\s*$")


def _landing(subject: str, trailers: list[str]) -> Source | None:
    """The pull request a commit of the content base lands: the one its `Source-PR:` lines name, or
    for a commit older than those the `(#N)` that ends its subject, a GitHub pull request."""
    named = set()
    for line in trailers:
        if m := _SOURCE_PR.fullmatch(line):
            path = m.group(2) if m.group(1) else f"{aq.GITHUB_HOST}/{m.group(2)}"
            named.add((path.casefold(), int(m.group(3))))
    if trailers:
        return named.pop() if len(named) == 1 else None
    old = _SUBJECT_PR.search(subject)
    return (aq.CONTENT_SOURCE, int(old.group(1))) if old else None


def history_of(checkout: Path, ref: str) -> History:
    """The first-parent history of `ref`: each commit's position, and the commit each pull request
    landed as. The messages are streamed, since together they are hundreds of megabytes."""
    process = subprocess.Popen(
        ["git", "-C", str(checkout), "log", "--first-parent", "--format=%x00%H%n%B", ref],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        encoding="utf-8",
        errors="replace",
    )
    order: list[str] = []
    landings: dict[Source, str | None] = {}
    subject, trailers = None, []

    def close():
        if order and (pull := _landing(subject or "", trailers)) is not None:
            landings[pull] = None if pull in landings else order[-1]

    with process:
        for line in process.stdout:
            if line.startswith("\0"):
                close()
                order.append(line[1:].strip())
                subject, trailers = None, []
            elif subject is None:
                subject = line
            elif line[:10].lower() == "source-pr:":
                trailers.append(line)
        close()
    if process.returncode:
        raise aq.AuditQueueError(f"content {checkout}: its history at {ref} cannot be read")
    return History({sha: len(order) - n for n, sha in enumerate(order)}, landings)


def library_history(cfg) -> History:
    """The content base's history as its repository has it now, from the round's checkout, or for a
    worker without one the clone credit findings are checked in."""
    from .credit_findings import evidence_checkout, published_base

    checkout = Path(cfg.checkout)
    if not (checkout / ".git").exists():
        checkout = evidence_checkout(Path(cfg.state) / "refs" / "content-evidence")
    tip = published_base(checkout)
    if not tip:
        raise aq.AuditQueueError("the content repository's history cannot be fetched to place assessments")
    try:
        return history_of(checkout, tip)
    except (OSError, subprocess.SubprocessError) as error:
        raise aq.AuditQueueError(f"the content repository's history cannot be read ({error})") from None


# --- landings kept between rounds -----------------------------------------------------------------


class LandingMemory:
    """The verified landings earlier rounds found (each row with only its target markers for a body)
    and when each item was last searched, per source. A description can be edited, so a landing not
    seen for REVALIDATE_S is `stale`: searched for again, and forgotten if that does not find it. An
    unreadable file is an empty memory."""

    def __init__(self, path: Path | None, now: float):
        self.path, self.now = path, now
        self.rows: dict[Source, dict] = {}
        self.searched: dict[str, dict[str, float]] = {}
        if path is None:
            return
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            rows = {(str(row["source"]), int(row["number"])): row for row in data["rows"]}
            for row in rows.values():
                if not (isinstance(row["body"], str) and row["state"] in ("MERGED", "CLOSED") and row["verified"]):
                    raise ValueError("a row is not a verified landing")
                row["seen"] = float(row["seen"])
            self.rows = rows
            self.searched = {
                str(item): {str(source): float(at) for source, at in times.items()}
                for item, times in data["searched"].items()
            }
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            self.rows, self.searched = {}, {}
            log(f"goal: ignoring the unreadable landing record {Path(path).name} ({error})")

    def keep(self, fact: dict) -> None:
        markers = "\n".join(m.group(0) for m in TARGET_MARKER_RE.finditer(fact["body"]))
        self.rows[(fact["source"], fact["number"])] = {**fact, "body": markers, "seen": self.now}

    def stale(self, row: dict) -> bool:
        return self.now - row["seen"] >= REVALIDATE_S

    def last_searched(self, item: TargetItem, sources: Iterable[str]) -> float:
        times = self.searched.get(f"{item.area}/{item.slug}", {})
        return min((times.get(source, 0.0) for source in sources), default=0.0)

    def record_search(self, item: TargetItem, sources: Iterable[str]) -> None:
        self.searched.setdefault(f"{item.area}/{item.slug}", {}).update(dict.fromkeys(sources, self.now))

    def save(self, listed: set[Key]) -> None:
        if self.path is None:
            return
        from .runtime_status import atomic_json

        names = {f"{area}/{slug}" for area, slug in listed}
        value = {
            "rows": [row for row in self.rows.values() if any(k in listed for k, _ in _markers(row["body"]))],
            "searched": {k: v for k, v in self.searched.items() if k in names},
        }
        try:
            atomic_json(Path(self.path), value)
        except OSError as error:
            log(f"goal: cannot record the landings found ({error})")


# --- the view -------------------------------------------------------------------------------------


def _marker_refs(record: dict) -> set[str]:
    return {str(e.get("ref")) for e in record["evidence"] if isinstance(e, dict) and e.get("kind") == "marker"}


def _cited_pull(ref: str) -> tuple[str, int | str]:
    """The source and number of the pull request a marker ref names (the inverse of `aq.marker_ref`);
    a ref no source has is taken as the content repository's."""
    for source in (aq.CONTENT_SOURCE, *aq.commit_sources()):
        if (number := aq.ref_number(source, ref)) is not None:
            return source, number
    return aq.CONTENT_SOURCE, ref


def _unreadable(source) -> bool:
    """Whether a read of a source that goes on without what it cannot read has failed this round."""
    return getattr(source, "unreadable", False) is True


def _source_name(source) -> str:
    return aq.source_of(source) or aq.CONTENT_SOURCE


class View:
    """`listed` with the records about its sections. `ledger` is the credit store as read; `history` loads
    the content repository's history, asked for only when an assessment judges a listed section."""

    def __init__(
        self,
        listed: Targets,
        roadmap: Path,
        ledger: dict,
        *,
        history: Callable[[], History] = History,
        memory: Path | None = None,
        now: float | None = None,
    ):
        self.listed = listed
        self.reported: set[Key] = set()  # sections this worker's account credited, by credits that hold nothing now
        self.now = time.time() if now is None else now
        self.items: dict[Key, TargetItem] = {(it.area, it.slug): it for it in listed.items()}
        chosen, _ = aq.sections([listed], roadmap)
        self.sections: dict[Key, aq.Section] = {(s.area, s.key): s for s in chosen}
        classifications, bulk = aq.read_classifications(roadmap)
        if bulk:
            log(
                f"goal: {len(bulk)} whole-roadmap fingerprint classification(s) do not name their sections; "
                "evidence for the texts they changed counts as evidence for an earlier text"
            )
        self.inputs = aq.Inputs(
            now=self.now,
            assessments=aq.read_assessments(roadmap),
            classifications=classifications,
            ledger={pair: chain for pair, chain in ledger.items() if (pair.area, pair.slug) in self.items},
            every_landing=True,
        )
        self.judged = {
            key
            for record in self.inputs.assessments
            if record.get("verdict") in JUDGING
            and (key := (record["section"]["focus"], record["section"]["id"])) in self.sections
        }
        self.landings: dict[Source, str | None] = {}
        if self.judged:
            found = history()
            self.inputs.revisions, self.landings = found.positions, found.landings
        self.memory = LandingMemory(memory, self.now)
        self.facts: dict[Source, dict] = {}
        self.shown: set[Source] = set()  # pull requests this round's reads returned
        self.open: set[Source] = set()  # those it was shown open
        self.unproven: set[Source] = set()  # landings this round found no queue proof for
        self.unsettled: dict[Source, dict] = {}  # those whose proof could not be read, as if it had been
        self.sources: list = []
        self.index = aq.Index(self.inputs)
        self.unread: set[str] = set()  # records of another fingerprint rule that nothing converts
        self.supposed: aq.Index | None = None  # the records with the landings this round could not read

    # Reading the forges.

    def _bears(self, source: str, row: dict) -> bool:
        """Whether `row`, once landed, is evidence for a listed item its roadmap has not archived.
        Queue proofs are fetched for these rows alone."""
        if row.get("baseRefName") != content_base():
            return False
        return any(
            (item := self.items.get(key)) is not None
            and not item.archived
            and marker.get("partial") is not True
            and not aq._excused(item, source, row)
            for key, marker in _markers(row.get("body") or "")
        )

    def _add_landed(self, rows: Iterable[dict], source) -> None:
        name = _source_name(source)
        for row in rows:
            row = {**row, "state": row.get("state") or "MERGED", "body": row.get("body") or ""}
            pull = (name, row.get("number"))
            self.shown.add(pull)
            # A closed row for a pull request listed as open may be from before it was reopened.
            if row["state"] == "OPEN" or (row["state"] == "CLOSED" and pull in self.open):
                continue
            if pull in self.unsettled:
                self.unsettled[pull] |= {"body": row["body"], "baseRefName": row.get("baseRefName")}
            if not self._bears(name, row):  # its description may have been edited since it was kept
                self.memory.rows.pop(pull, None)
                self.facts.pop(pull, None)
                continue
            if pull in self.unproven:
                continue
            known = self.memory.rows.get(pull)
            facts = [{**known, "body": row["body"]}] if known else aq.landing_facts([row], source)
            for fact in facts:
                if fact["verified"]:
                    fact = {**fact, "source": name}
                    self.memory.keep(fact)
                    self.facts[pull] = fact
                else:
                    self.unproven.add(pull)
                    if row["number"] in getattr(source, "unproved", ()):
                        self.unsettled[pull] = {**fact, "verified": True, "source": name}

    def _opened(self, rows: Iterable[dict], name: str) -> list[dict]:
        """The rows of pull requests shown open that name a listed item, as facts. Whatever its markers
        say, one shown open is a landing no more: it was reopened since."""
        out = []
        for row in rows:
            pull, body = (name, row["number"]), row.get("body") or ""
            self.shown.add(pull)
            self.open.add(pull)
            for landings in (self.memory.rows, self.facts, self.unsettled):
                landings.pop(pull, None)
            if any(key in self.items for key, _ in _markers(body)):
                out.append({**row, "state": "OPEN", "body": body, "verified": False, "source": name})
        return out

    def observe(self, sources: Iterable) -> None:
        """The open pull requests of each source, its recent landings, the landings earlier rounds
        found there, and at most PREREQUISITE_SEARCHES searches for older ones (`_search_unseen`)."""
        self.sources = list(sources)
        names = [_source_name(source) for source in self.sources]
        for key, row in self.memory.rows.items():
            if key[0] in names and self._bears(key[0], row):
                self.facts[key] = row
        for source, name in zip(self.sources, names, strict=True):
            rows = source.open_prs()
            if rows is None:
                raise SourceUnavailable("open pull requests are unavailable for the target list")
            opened = self._opened(rows, name)
            recent = source.merged_prs(f"{MERGED_SEARCH} base:{content_base()} sort:updated-desc", limit=MERGED_LIMIT)
            self._add_landed(recent, source)
            for row in opened:
                self.facts.setdefault((name, row["number"]), row)
        self._refresh()
        self._search_unseen([n for source, n in zip(self.sources, names, strict=True) if not _unreadable(source)])
        self.memory.save(set(self.items))
        if self.unread:
            log(f"goal: {aq.unconverted_note(sorted(self.unread))}")

    def _search_unseen(self, names: list[str]) -> None:
        """Search for landings the listings may have missed: those of items whose kept landing is due
        another look, those a confirming assessment cites, and, in a v1 list, where a landing can
        complete an item by itself (`_landing_counts`), those of any other prerequisite."""
        live = self.targets()
        needed = {slug for it in live.items() if it.status == "open" for slug in it.needs}
        seen = self._seen()
        stale = {
            key
            for pull, row in self.memory.rows.items()
            if pull[0] in names and self.memory.stale(row)
            for key, _ in _markers(row["body"])
        }
        ranked = []
        for item in live.items():
            key = (item.area, item.slug)
            searched = self.memory.last_searched(item, names)
            if key in stale:
                rank = 0
            elif item.status == "done" or item.slug not in needed or self.now - searched < SEARCH_AGAIN_S:
                continue
            elif self._cited(key).keys() - seen:
                rank = 1
            elif self.listed.version == 1:
                rank = 2
            else:
                continue
            waits = any((dep := live.find(slug)) is None or dep.status != "done" for slug in item.needs)
            ranked.append(((rank, searched, waits), self.items[key]))
        ranked.sort(key=lambda pair: pair[0])
        if len(ranked) > PREREQUISITE_SEARCHES:
            log(
                f"goal: {len(ranked)} section(s) may have landings the recent ones do not show; "
                f"searching {PREREQUISITE_SEARCHES} this round"
            )
        for _, item in ranked[:PREREQUISITE_SEARCHES]:
            self._search(item)
        if ranked:
            self._refresh()

    def _seen(self) -> set[str | None]:
        return {aq.marker_ref(*pull) for pull, fact in self.facts.items() if fact["verified"]}

    def _cited(self, key: Key, carried: frozenset = frozenset()) -> dict[str, tuple[int, str]]:
        """The marker refs confirming assessments of the section name, each with the text it was confirmed
        for: one of `carried` if any, else the last."""
        found: dict[str, tuple[int, str]] = {}
        for record in self.index.assessments.get(key, ()):
            if record.get("verdict") == "confirms":
                for ref in _marker_refs(record):
                    if found.get(ref) not in carried:
                        found[ref] = (record["fp_rule"], aq.shown(record["fp"]))
        return found

    def _search(self, item: TargetItem) -> None:
        """Search each source for the item's own landings, and past a listing that may be cut short
        even when it shows one: that landing may be rejected, and an older one confirmed."""
        for source in self.sources:
            query = _item_search(item)
            self._add_landed(source.merged_prs(query, limit=30), source)
            beyond = getattr(source, "merged_beyond_listing", None)
            if beyond is not None:
                self._add_landed(beyond(query, limit=30), source)
        names = [_source_name(source) for source in self.sources if not _unreadable(source)]
        self.memory.record_search(item, names)
        for pull, row in list(self.memory.rows.items()):
            named = any(key == (item.area, item.slug) for key, _ in _markers(row["body"]))
            if named and pull[0] in names and self.memory.stale(row):
                del self.memory.rows[pull]
                self.facts.pop(pull, None)

    def _search_open(self, item: TargetItem) -> bool:
        """Whether a source has an open pull request for the item beyond its open listing, which is then
        among the facts as if listed. A merged row already read is the later one and stands."""
        found = False
        for source in self.sources:
            name = _source_name(source)
            rows = [
                row
                for row in open_beyond(item, source)
                if self.facts.get((name, row["number"]), {}).get("state") != "MERGED"
            ]
            self.facts |= {(name, row["number"]): row for row in self._opened(rows, name)}
            found = found or bool(rows)
        return found

    def _refresh(self) -> None:
        self.inputs.landings = [self._placed(pull, fact) for pull, fact in self.facts.items()]
        self.index = aq.Index(self.inputs)
        self.supposed = self._suppose()

    def _placed(self, pull: Source, fact: dict) -> dict:
        """`fact` with the commit the library's history gives it, unless it names one."""
        sha = fact.get("revision") or self.landings.get(pull)
        return {**fact, "revision": sha} if sha else fact

    def _suppose(self) -> aq.Index | None:
        """The records with the landings added that the round knows of but could not read, each as if it
        had been: those whose queue proof could not be read, and those a confirming assessment cites in
        a repository this round could not read or does not, each complete for the text it was confirmed
        for. None when there are none."""
        unseen = []
        unread = any(_unreadable(source) for source in self.sources)
        if unread or aq.CONTENT_SOURCE not in map(_source_name, self.sources):
            for key in self.sections.keys() & self.index.assessments.keys():
                for ref, (rule, fp) in self._cited(key, self._carried(self.sections[key])).items():
                    pull = _cited_pull(ref)
                    if pull not in self.shown and pull not in self.facts:
                        row = {"source": pull[0], "number": pull[1], "baseRefName": self.inputs.base}
                        row = self._placed(pull, {**row, "state": "MERGED", "verified": True})
                        unseen.append((key, (row, [{"fp": fp, "fp_rule": rule}])))
        if not (unseen or self.unsettled):
            return None
        unsettled = [self._placed(pull, fact) for pull, fact in self.unsettled.items()]
        supposed = aq.Index(replace(self.inputs, landings=[*self.inputs.landings, *unsettled]))
        for key, landing in unseen:
            supposed.landings.setdefault(key, []).append(landing)
        return supposed

    # Judging the items.

    def _saved_mark_counts(self, item: TargetItem, section: aq.Section) -> bool:
        """Whether a saved `[x]` still completes a section its evidence does not. A mark says neither
        what it judged nor which text, so any assessment of the current text that rejects evidence or
        finds the section incomplete ends it."""
        return item.status == "done" and not self._verdicts(section) & {"rejects", "incomplete"}

    def _carried(self, section: aq.Section) -> frozenset:
        return aq.carried(section, self.index.classifications.get(section.key, []))

    def credit_states(self) -> dict[cr.Pair, cr.PairState]:
        """The credit pairs that count for a listed section's current text (`aq.credit_states`)."""
        out = {}
        for key in self.sections.keys() & self.index.chains.keys():
            out |= aq.credit_states(self.sections[key], self.inputs, self.index)
        return out

    def _verdicts(self, section: aq.Section) -> set[str]:
        """The verdicts of the assessments of the section's current text, or one it equals editorially."""
        records = self.index.assessments.get((section.area, section.key), ())
        carried = self._carried(section) if records else ()
        return {r["verdict"] for r in records if (r["fp_rule"], aq.shown(r["fp"])) in carried}

    def _landing_counts(self, item: TargetItem, section: aq.Section, got: aq.Gathered) -> bool:
        """Whether, in a v1 list, a landed complete marker makes the item done with nothing confirming
        it, as it did before there were assessments, whichever text of the section it records.

        Verdicts on the section's current text, or on the text the marker records, end that as they
        would for a reviewed landing; so does a change classified `strengthened` that leads to the
        current text, unless the marker records a text from after it. An item the list holds needs a
        marker for its current text: another may be for an earlier section of its slug."""
        if self.listed.version != 1:
            return False
        carried = self._carried(section)
        cut = any(
            c["kind"] == "strengthened" and (c["fp_rule"], c["to_fp"]) in carried
            for c in got.records["classifications"]
        )
        current = (section.fp_rule, section.fp)
        for m in got.records["markers"]:
            if m["landing"] != "merged" or not m["verified"] or m["partial"]:
                continue
            own = (m["fp_rule"], m["fp"]) if "fp" in m else None
            if own not in carried and (cut or item.held):
                continue
            if all(self._stands(m, section, text, got) for text in {current, own or current}):
                return True
        return False

    @staticmethod
    def _stands(marker: dict, section: aq.Section, text: tuple[int, str], got: aq.Gathered) -> bool:
        """Whether the landing, as if reviewed against `text`, completes the section as `text` has it."""
        rule, fp = text
        reviewed = {**marker, "fp_rule": rule, "fp": fp, "reviewer": "the list's format"}
        records = {**got.records, "markers": [reviewed], "credit_chains": []}
        return aq._state().effective({**section.spec(), "fp_rule": rule, "fp": fp}, records).unlocks_dependants

    def _unfingerprinted(self, item: TargetItem) -> TargetItem:
        rows = self.index.landings.get((item.area, item.slug), ())
        proven = [{**row, "state": "MERGED"} for row, _ in rows if row["verified"]]
        if item.status == "done" or landed([item], proven):
            return replace(item, status="done")
        if any(row["state"] == "OPEN" for row, _ in rows):
            return replace(item, status="inflight")
        unread = landed([item], ({**row, "state": "MERGED"} for row in self.unsettled.values()))
        return replace(item, status="inflight", note="unseen") if unread else item

    def _judge(self, item: TargetItem) -> tuple[TargetItem, tuple[str, ...]]:
        """`item` at its effective status, and the records that decided it."""
        section = self.sections.get((item.area, item.slug))
        if section is None:
            return self._unfingerprinted(item), ()
        state, got = aq.state_of(section, self.inputs, self.index)
        self.unread.update(aq.unconverted(section, state, got))
        credited = any(b.startswith("credit:") for b in state.basis)
        if (
            state.unlocks_dependants
            or self._saved_mark_counts(item, section)
            or self._landing_counts(item, section, got)
        ):
            done = replace(item, status="done", credit="confirmed" if credited and state.unlocks_dependants else None)
            return done, state.basis
        if state.status == "held":
            return replace(
                item, status="inflight", credit="malformed", credit_problem=self._problem(state)
            ), state.basis
        if state.status == "provisional":
            landing = any(b.startswith(("marker:", "mark:")) for b in state.basis)
            return replace(
                item, status="inflight", credit="live" if credited else None, note="landed" if landing else ""
            ), state.basis
        if state.status == "in-flight":
            return replace(item, status="inflight"), state.basis
        if self.supposed is not None:  # what the landings it could not read would make of it, were they read
            state, got = aq.state_of(section, self.inputs, self.supposed)
            if state.status != "open" or self._landing_counts(item, section, got):
                return replace(item, status="inflight", note="unseen"), state.basis
        assessed = any(b.startswith("assessment:") for b in state.basis)
        if (item.area, item.slug) in self.reported and not assessed and item.status == "open":
            return replace(item, status="inflight", credit="reported"), state.basis
        full = any(m["landing"] == "merged" and m["verified"] and not m["partial"] for m in got.records["markers"])
        note = "reopened" if assessed else "earlier-text" if full else ""
        return replace(item, status="open" if item.status == "done" else item.status, note=note), state.basis

    def _problem(self, state) -> str:
        for pair, chain in sorted(self.inputs.ledger.items()):
            if f"chain:{pair.ref}" in state.basis:
                return cr.pair_state(pair, chain.records, self.now).problem or "its records disagree"
        return "its records disagree"

    def targets(self) -> Targets:
        return replace(
            self.listed,
            areas={area: [self._judge(item)[0] for item in items] for area, items in self.listed.areas.items()},
        )

    def settle(self, item: TargetItem) -> str | None:
        """Why `item` is not to be taken once its own pull requests, of any age, are searched; None
        when it is open and what it needs is still done. A pull request found there may no longer
        complete another item it names, or be open again, so what the item needs is judged again."""
        listed = self.items[(item.area, item.slug)]
        self._search(listed)
        why = self._withheld(listed)
        if why is None and self._search_open(listed):
            why = self._withheld(listed)
        return why

    def _withheld(self, listed: TargetItem) -> str | None:
        """`settle`'s answer from what has been read so far."""
        self._refresh()
        self.memory.save(set(self.items))
        found, basis = self._judge(listed)
        if found.status != "open":
            return f"is {found.status} by {', '.join(basis) or 'a pull request'}"
        for slug in listed.needs:
            if (dep := self.listed.find(slug)) is None or self._judge(dep)[0].status != "done":
                return f"needs {slug}, which is not done"
        return None


def read(listed: Targets, roadmap: Path, store, reported: Callable, **options) -> View:
    """A View of `listed` with the credits of `store`; `reported(store, states)` names those of its
    credit pairs, with their states, that this worker's account already reported. StoreUnavailable when
    the store cannot be read."""
    view = View(listed, roadmap, store.read(), **options)
    states = view.credit_states()
    for pair, state in sorted(states.items()):
        if state.state == "malformed":
            log(
                f"target list: credit chain of {pair.key} (fp {pair.fp_rule}:{pair.fp}) cannot be read: {state.problem}"
            )
    view.reported = {(pair.area, pair.slug) for pair in reported(store, states)}
    return view
