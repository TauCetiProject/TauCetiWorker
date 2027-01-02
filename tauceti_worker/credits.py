"""Credits: a recorded finding that a section of a goal is already in the library.

A worker handed a section that it finds already landed names the evidence (landed pull requests,
declarations, or existing Mathlib material) instead of opening a pull request, and the worker records
a credit. While live, a credit keeps the section from being handed out again; it does not make the
section done. A confirmation by another account, recording that it compared the cited declarations
with the whole section, makes it done. docs/credits.md has the rules; what the rest of the worker uses:

    Pair.of(item)                    the (section, fingerprint) a list item's credits are about
    pair_state(pair, records, now)   what the records of one pair amount to, at a time
    one_window(states)               the states of pairs whose texts share one automatic window
    store_for(state_dir)             the credit store of this worker, for reading and writing
    record_credit / confirm / withdraw   append one record, by compare-and-swap

Records live in the shared claims repository, one chain of commits per pair:

    refs/tauceti-credits/v1/<area>/<slug>/<fp_rule>/<fp>

Each commit is one record (an empty tree; the message is the record's JSON) whose parent is the
record before it, so a ref's history is the pair's history. A record is never rewritten or deleted,
and claim.sh's `gc` deletes only `refs/tauceti-claims/*`. Every rule here depends on what the
records say (pair, times, who), never on the order in which they were written.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path

NS = "refs/tauceti-credits/v1"
SCHEMA = "tauceti-credit/v1"
LIFETIME_S = 30 * 86400
STATEMENT = "compared the cited declarations with the whole section"
KINDS = ("credit", "confirmation", "withdrawal")

_AREA = re.compile(r"[A-Za-z0-9_-]+")
_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_FP = re.compile(r"[0-9a-f]{12,64}")
_SHA = re.compile(r"[0-9a-f]{40}")
_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_NAME = re.compile(r"[^\s`]{1,300}")


class StoreUnavailable(Exception):
    """The credit store could not be read or written. Never the same as a store without credits."""


class StoreConflict(Exception):
    """The pair's chain moved since it was read; the write examined an older record."""


class NotWritable(Exception):
    """This worker cannot write credits to the shared store (it leases elsewhere)."""


class Refused(Exception):
    """A confirmation or withdrawal that the records do not allow."""


@dataclass(frozen=True, order=True)
class Pair:
    area: str
    slug: str
    fp_rule: int
    fp: str

    @property
    def ref(self) -> str:
        return f"{NS}/{self.area}/{self.slug}/{self.fp_rule}/{self.fp}"

    @property
    def key(self) -> str:
        return f"{self.area}/{self.slug}"

    @classmethod
    def of(cls, item) -> Pair | None:
        """The pair of a target-list item, or None for an item without a fingerprint and its rule."""
        if item.fp is None or item.fp_rule is None:
            return None
        return cls.checked(item.area, item.slug, item.fp_rule, item.fp)

    @classmethod
    def checked(cls, area, slug, fp_rule, fp) -> Pair | None:
        if (
            not isinstance(area, str)
            or not _AREA.fullmatch(area)
            or not isinstance(slug, str)
            or not _SLUG.fullmatch(slug)
            or ".." in slug
            or slug.endswith((".", ".lock"))
            or type(fp_rule) is not int
            or fp_rule < 1
            or not isinstance(fp, str)
            or not _FP.fullmatch(fp)
        ):
            return None
        return cls(area, slug, fp_rule, fp)

    @classmethod
    def from_ref(cls, ref: str) -> Pair | None:
        parts = ref.removeprefix(NS + "/").split("/") if ref.startswith(NS + "/") else []
        if len(parts) != 4 or not parts[2].isdigit():
            return None
        return cls.checked(parts[0], parts[1], int(parts[2]), parts[3])


@dataclass(frozen=True)
class Record:
    oid: str
    data: dict

    @property
    def kind(self) -> str:
        return self.data.get("kind", "")


# --- records ---------------------------------------------------------------------------------------


def _text(value, limit=4000) -> bool:
    return isinstance(value, str) and 0 < len(value.strip()) and len(value) <= limit


def _time(value) -> bool:
    return type(value) is int and 0 < value < 2**53


def _account(value) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 200 and not any(c.isspace() for c in value)


def same_account(a: str, b: str) -> bool:
    return a.casefold() == b.casefold()


def check_evidence(evidence) -> str | None:
    """Why `evidence` is not a credit's evidence, or None."""
    if not isinstance(evidence, dict) or set(evidence) - {"pulls", "declarations", "mathlib", "coverage"}:
        return "evidence must be an object of pulls, declarations, mathlib and coverage"
    pulls, names, mathlib = evidence.get("pulls", []), evidence.get("declarations", []), evidence.get("mathlib")
    if not isinstance(pulls, list) or not all(
        isinstance(p, dict)
        and set(p) == {"number", "url"}
        and type(p["number"]) is int
        and p["number"] > 0
        and isinstance(p["url"], str)
        and p["url"].startswith("https://")
        for p in pulls
    ):
        return "pulls must be landed pull requests, each a number and a URL"
    if not isinstance(names, list) or not all(
        isinstance(d, dict)
        and set(d) <= {"name", "in", "checked"}
        and isinstance(d.get("name"), str)
        and _NAME.fullmatch(d["name"])
        and d.get("in") in ("TauCeti", "Mathlib")
        and type(d.get("checked", False)) is bool
        for d in names
    ):
        return "declarations must each be a name, in TauCeti or Mathlib"
    if mathlib is not None and not _text(mathlib):
        return "mathlib must be a note or absent"
    if not (pulls or names or mathlib):
        return "evidence must name a pull request, a declaration or Mathlib material"
    if not _text(evidence.get("coverage"), 20000):
        return "evidence must say how it covers the whole section (coverage)"
    return None


def credit_record(
    pair: Pair,
    *,
    repository: str,
    revision: str,
    evidence: dict,
    author: str,
    worker: str = "",
    roadmap_sha: str = "",
    now: float | None = None,
    lifetime: int = LIFETIME_S,
) -> dict:
    created = int(time.time() if now is None else now)
    data = {
        "schema": SCHEMA,
        "kind": "credit",
        "focus": pair.area,
        "id": pair.slug,
        "fp": pair.fp,
        "fp_rule": pair.fp_rule,
        "content": {"repository": repository, "revision": revision},
        "evidence": evidence,
        "author": author,
        "created_at": created,
        "expires_at": created + lifetime,
    }
    if worker:
        data["worker"] = worker
    if roadmap_sha:
        data["roadmap_sha"] = roadmap_sha
    problem = check(pair, data)
    if problem:
        raise ValueError(problem)
    return data


def confirmation_record(credit: str, reviewer: str, *, note: str = "", now: float | None = None) -> dict:
    data = {
        "schema": SCHEMA,
        "kind": "confirmation",
        "credit": credit,
        "reviewer": reviewer,
        "statement": STATEMENT,
        "at": int(time.time() if now is None else now),
    }
    if note:
        data["note"] = note
    return data


def withdrawal_record(credit: str, by: str, reason: str, *, now: float | None = None) -> dict:
    return {
        "schema": SCHEMA,
        "kind": "withdrawal",
        "credit": credit,
        "by": by,
        "reason": reason,
        "at": int(time.time() if now is None else now),
    }


def check(pair: Pair, data) -> str | None:
    """Why `data` is not a well-formed record of `pair`'s chain, or None. A credit must name the pair
    its ref names, so a record cannot be moved to another section or fingerprint."""
    if not isinstance(data, dict) or data.get("schema") != SCHEMA or data.get("kind") not in KINDS:
        return "not a credit record"
    kind = data["kind"]
    if kind == "credit":
        keys = {"schema", "kind", "focus", "id", "fp", "fp_rule", "content", "evidence", "author", "created_at"}
        if not keys | {"expires_at"} <= set(data) or set(data) - keys - {"expires_at", "worker", "roadmap_sha"}:
            return "credit fields"
        if (data["focus"], data["id"], data["fp_rule"], data["fp"]) != (pair.area, pair.slug, pair.fp_rule, pair.fp):
            return "credit names another section or fingerprint than its ref"
        content = data["content"]
        if (
            not isinstance(content, dict)
            or set(content) != {"repository", "revision"}
            or not _text(content["repository"], 300)
            or not isinstance(content["revision"], str)
            or not _SHA.fullmatch(content["revision"])
        ):
            return "credit content must name a repository and a full commit"
        if "roadmap_sha" in data and not (isinstance(data["roadmap_sha"], str) and _SHA.fullmatch(data["roadmap_sha"])):
            return "credit roadmap_sha"
        if "worker" in data and not _text(data["worker"], 200):
            return "credit worker"
        if not _account(data["author"]):
            return "credit author"
        if not (_time(data["created_at"]) and _time(data["expires_at"])):
            return "credit times"
        if not 0 < data["expires_at"] - data["created_at"] <= LIFETIME_S:
            return f"a credit lives at most {LIFETIME_S // 86400} days"
        return check_evidence(data["evidence"])
    if not isinstance(data.get("credit"), str) or not _OID.fullmatch(data["credit"]) or not _time(data.get("at")):
        return f"{kind} must name a credit and a time"
    if kind == "confirmation":
        if set(data) - {"schema", "kind", "credit", "reviewer", "statement", "at", "note"}:
            return "confirmation fields"
        if not _account(data.get("reviewer")) or data.get("statement") != STATEMENT:
            return "a confirmation names its reviewer and states that they " + STATEMENT
        if "note" in data and not _text(data["note"]):
            return "confirmation note"
        return None
    if set(data) != {"schema", "kind", "credit", "by", "reason", "at"}:
        return "withdrawal fields"
    if not _account(data["by"]) or not _text(data["reason"]):
        return "a withdrawal names who withdrew it and why"
    return None


# --- state -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class CreditState:
    record: Record
    state: str  # live | confirmed | expired | unconfirmed | withdrawn
    confirmed_by: tuple[Record, ...] = ()
    withdrawn_by: tuple[Record, ...] = ()

    @property
    def author(self) -> str:
        return self.record.data["author"]


@dataclass(frozen=True)
class PairState:
    """What the records of one pair amount to. `state` is one of:

    none        no records
    live        an unconfirmed credit inside the pair's one automatic window: hand the item to nobody,
                and do not count it as done
    confirmed   a credit another account confirmed: done
    expired     credits exist, none live or confirmed: holds nothing
    withdrawn   every credit was withdrawn: holds nothing
    malformed   a record of the chain cannot be read: hand the item to nobody, and do not count it
                as done, until the chain is repaired

    `window_spent` is whether some credit has ever been `expired` or `unconfirmed`, including one
    confirmed or withdrawn since; None only when a credit dated after `now` makes the credits'
    states disagree about whether the window has ended.
    """

    pair: Pair
    state: str
    credits: tuple[CreditState, ...] = ()
    window_end: int | None = None
    problem: str = ""
    window_spent: bool | None = False

    @property
    def holds(self) -> bool:
        return self.state in ("live", "malformed")

    @property
    def done(self) -> bool:
        return self.state == "confirmed"


def pair_state(pair: Pair, records: Iterable[Record], now: float) -> PairState:
    """The pair's state at `now`.

    The pair has one automatic window, from its credits' records alone: it ends at the earliest
    `expires_at` among all its credits, withdrawn ones included. An unconfirmed credit holds the
    section only inside that window, so a further credit cannot extend the delay, whatever evidence
    it names. A credit recorded after the window ended is `unconfirmed`: kept, and done only once
    confirmed. A confirmation counts when its reviewer is not the credit's author; a withdrawal
    outranks confirmations, whichever was written first."""
    records = list(records)
    if not records:
        return PairState(pair, "none")
    for record in records:
        problem = check(pair, record.data)
        if problem:
            return PairState(pair, "malformed", problem=f"record {record.oid[:12]}: {problem}")
    credits = {r.oid: r for r in records if r.kind == "credit"}
    confirmations: dict[str, list[Record]] = {oid: [] for oid in credits}
    withdrawals: dict[str, list[Record]] = {oid: [] for oid in credits}
    for record in records:
        if record.kind == "credit":
            continue
        target = credits.get(record.data["credit"])
        if target is None:
            return PairState(pair, "malformed", problem=f"record {record.oid[:12]}: names no credit of this pair")
        if record.kind == "withdrawal":
            withdrawals[target.oid].append(record)
        elif not same_account(record.data["reviewer"], target.data["author"]):
            confirmations[target.oid].append(record)
    if not credits:
        return PairState(pair, "malformed", problem="a chain without a credit")
    window_end = min(r.data["expires_at"] for r in credits.values())
    states = []
    for oid, record in credits.items():
        if withdrawals[oid]:
            state = "withdrawn"
        elif confirmations[oid]:
            state = "confirmed"
        elif record.data["created_at"] >= window_end:
            state = "unconfirmed"
        elif now < window_end:
            state = "live"
        else:
            state = "expired"
        states.append(CreditState(record, state, tuple(confirmations[oid]), tuple(withdrawals[oid])))
    states.sort(key=lambda s: (s.record.data["created_at"], s.record.oid))
    found = {s.state for s in states}
    overall = next(
        (name for state, name in (("confirmed", "confirmed"), ("live", "live")) if state in found),
        "expired" if found & {"expired", "unconfirmed"} else "withdrawn",
    )
    return PairState(pair, overall, tuple(states), window_end, window_spent=_window_spent(states, window_end, now))


def _window_spent(states: list[CreditState], window_end: int, now: float) -> bool | None:
    """Whether some credit was ever `expired` or `unconfirmed`: past the window, it had no
    withdrawal or counting confirmation dated by the window's end or by its own creation if later."""
    found = {s.state for s in states}
    if found & {"expired", "unconfirmed"}:
        return None if "live" in found else True
    if now < window_end:
        return False
    for s in states:
        settled = [r.data["at"] for r in (*s.withdrawn_by, *s.confirmed_by)]
        if not settled or min(settled) > max(window_end, s.record.data["created_at"]):
            return True
    return False


def one_window(states: dict[Pair, PairState]) -> dict[Pair, PairState]:
    """`states`, those of one section's pairs whose texts editorial changes carry to the current one,
    with the one automatic window such texts share (`section_state`): once a pair has spent it, a live
    credit of another holds nothing, and that pair is `expired` here. Until then the window of every live
    pair ends with the first of theirs."""
    spent = {pair: state.window_end for pair, state in states.items() if state.window_spent is not False}
    live = [state.window_end for state in states.values() if state.state == "live"]
    out = {}
    for pair, state in states.items():
        if state.state == "live":
            ended = [end for other, end in spent.items() if other != pair]
            if ended:
                lapsed = (replace(c, state="expired") if c.state == "live" else c for c in state.credits)
                state = replace(state, state="expired", credits=tuple(lapsed), window_end=min(ended))
            else:
                state = replace(state, window_end=min(live))
        out[pair] = state
    return out


def states(ledger: dict[Pair, Chain], now: float | None = None) -> dict[Pair, PairState]:
    stamp = time.time() if now is None else now
    return {pair: pair_state(pair, chain.records, stamp) for pair, chain in ledger.items()}


# --- the store -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Chain:
    tip: str
    records: tuple[Record, ...] = field(default=())


def _no_environment():
    return contextlib.nullcontext()


class Store:
    """The credit refs of one repository, read and written with Git alone (ls-remote, fetch, push),
    so the same code serves any forge. `directory` is a private bare repository used as a cache;
    `activate` is entered around every Git command (credentials); `writable` is None when this
    account may write here, else why not; `account` names who writes."""

    def __init__(
        self,
        url: str,
        directory: Path,
        *,
        name: str = "",
        env: dict | None = None,
        activate: Callable[[], contextlib.AbstractContextManager] = _no_environment,
        writable: Callable[[], str | None] | str | None = None,
        account: Callable[[], str] | str = "",
    ):
        self.url, self.directory, self.name = url, Path(directory), name or url
        self.env, self.activate = env, activate
        self._writable, self._account = writable, account

    def account(self) -> str:
        with self.activate():
            value = self._account() if callable(self._account) else self._account
        if not _account(value):
            raise StoreUnavailable(f"credits: the account writing to {self.name} is unknown")
        return value

    def why_not_writable(self) -> str | None:
        with self.activate():
            return self._writable() if callable(self._writable) else self._writable

    def _git(self, *args, data: str | None = None, check: bool = True, env: dict | None = None):
        base = dict(os.environ if self.env is None else self.env)
        base.update(env or {})
        try:
            result = subprocess.run(
                ["git", "--git-dir", str(self.directory), *args],
                input=data,
                capture_output=True,
                text=True,
                timeout=120,
                env=base,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise StoreUnavailable(f"credits: git {args[0]} failed ({type(error).__name__})") from None
        if check and result.returncode:
            raise StoreUnavailable(f"credits: git {args[0]} on {self.name} failed: {result.stderr.strip()[-300:]}")
        return result

    @contextlib.contextmanager
    def _session(self):
        from .overlap_support import locked

        try:
            with locked(self.directory.with_name(self.directory.name + ".lock"), timeout=120), self.activate():
                if not (self.directory / "HEAD").exists():
                    self.directory.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    self._git("init", "--quiet", "--bare")
                yield
        except OSError as error:
            raise StoreUnavailable(f"credits: local credit cache unavailable ({error})") from None

    def read(self) -> dict[Pair, Chain]:
        """Every pair's chain, as the remote has it now. StoreUnavailable when it cannot be read."""
        with self._session():
            return self._read()

    def _read(self) -> dict[Pair, Chain]:
        self._git("fetch", "--quiet", "--no-tags", "--prune", "--no-write-fetch-head", self.url, f"+{NS}/*:{NS}/*")
        return _walk(self._git)

    def _remote_tip(self, ref: str) -> str:
        out = self._git("ls-remote", self.url, ref).stdout.split()
        return out[0] if out else ""

    def _chain_contains(self, ref: str, oid: str) -> bool:
        self._git("fetch", "--quiet", "--no-tags", "--no-write-fetch-head", self.url, f"+{ref}:{ref}")
        return self._git("merge-base", "--is-ancestor", oid, ref, check=False).returncode == 0

    def append(self, pair: Pair, expected: str, data: dict) -> str:
        """Add `data` after `expected` (the tip this writer read; "" for a new chain). StoreConflict if
        the chain moved in between, NotWritable if this account may not write here."""
        why = self.why_not_writable()
        if why:
            raise NotWritable(why)
        problem = check(pair, data)
        if problem:
            raise ValueError(problem)
        with self._session():
            tree = self._git("hash-object", "-t", "tree", "-w", "--stdin", data="").stdout.strip()
            names = {
                "GIT_AUTHOR_NAME": "tauceti-credit",
                "GIT_AUTHOR_EMAIL": "credit@tauceti.invalid",
                "GIT_COMMITTER_NAME": "tauceti-credit",
                "GIT_COMMITTER_EMAIL": "credit@tauceti.invalid",
            }
            parent = ["-p", expected] if expected else []
            body = json.dumps(data, sort_keys=True, ensure_ascii=False) + "\n"
            new = self._git("commit-tree", tree, *parent, data=body, env=names).stdout.strip()
            pushed = self._git(
                "push",
                "--quiet",
                f"--force-with-lease={pair.ref}:{expected}",
                self.url,
                f"{new}:{pair.ref}",
                check=False,
            )
            if pushed.returncode == 0:
                return new
            # A lost response can hide a write that landed, and another writer may have appended after
            # it: look for it in the remote chain before calling it a conflict.
            observed = self._remote_tip(pair.ref)
            if observed == new or (observed not in ("", expected) and self._chain_contains(pair.ref, new)):
                return new
            if observed != expected:
                raise StoreConflict(f"credits: {pair.key} changed since it was read")
            raise StoreUnavailable(f"credits: push to {self.name} failed: {pushed.stderr.strip()[-300:]}")


def _walk(git) -> dict[Pair, Chain]:
    """Every pair's chain from the credit refs a repository already holds; `git(*args, data=)` runs Git
    in it."""
    listing = git("for-each-ref", "--format=%(objectname) %(refname)", NS + "/").stdout.split("\n")
    tips: dict[Pair, str] = {}
    for line in filter(None, listing):
        oid, ref = line.split(" ", 1)
        pair = Pair.from_ref(ref)
        if pair is not None:
            tips[pair] = oid
    if not tips:
        return {}
    log = git("log", "--format=%H %P%x00%B%x00", "--stdin", data="\n".join(tips.values()) + "\n").stdout
    commits: dict[str, tuple[list[str], str]] = {}
    fields = log.split("\x00")
    for head, body in zip(fields[0::2], fields[1::2], strict=False):
        ids = head.strip().split()
        if ids:
            commits[ids[0]] = (ids[1:], body)
    ledger = {}
    for pair, tip in tips.items():
        records, oid, seen = [], tip, set()
        while oid:
            if oid in seen or oid not in commits:
                raise StoreUnavailable(f"credits: the chain of {pair.key} cannot be walked")
            seen.add(oid)
            parents, body = commits[oid]
            try:
                data = json.loads(body)
            except ValueError:
                data = None
            if len(parents) > 1 or not isinstance(data, dict):
                data = {"unreadable": "a merge commit" if len(parents) > 1 else body[:200]}
            records.append(Record(oid, data))
            oid = parents[0] if parents else ""
        ledger[pair] = Chain(tip, tuple(reversed(records)))
    return ledger


def local_ledger(repository: Path) -> dict[Pair, Chain]:
    """Every pair's chain in a local clone of the claims repository, as of the credit refs it holds
    (`git fetch <url> '+refs/tauceti-credits/v1/*:refs/tauceti-credits/v1/*'` brings them). Reads
    nothing else; StoreUnavailable when the clone cannot be read."""

    def git(*args, data=None):
        try:
            result = subprocess.run(
                ["git", "-C", str(repository), *args], input=data, capture_output=True, text=True, timeout=120
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise StoreUnavailable(f"credits: git {args[0]} failed ({type(error).__name__})") from None
        if result.returncode:
            raise StoreUnavailable(f"credits: git {args[0]} in {repository} failed: {result.stderr.strip()[-300:]}")
        return result

    return _walk(git)


def chain_of(ledger: dict[Pair, Chain], pair: Pair) -> Chain:
    return ledger.get(pair, Chain(""))


def record_credit(store: Store, pair: Pair, data: dict, *, attempts: int = 3) -> str:
    """Append a credit to its pair's chain. A credit depends on no other record, so a write that lost
    a race is made again after the newer records."""
    for _ in range(attempts):
        try:
            return store.append(pair, chain_of(store.read(), pair).tip, data)
        except StoreConflict:
            continue
    raise StoreUnavailable(f"credits: {pair.key} kept changing; the credit was not recorded")


def find_credit(ledger: dict[Pair, Chain], prefix: str) -> tuple[Pair, Record]:
    """The credit whose record id starts with `prefix` (at least 7 hex digits)."""
    if not re.fullmatch(r"[0-9a-f]{7,64}", prefix):
        raise Refused(f"{prefix!r} is not a credit id (7 or more hex digits)")
    found = [
        (pair, record)
        for pair, chain in ledger.items()
        for record in chain.records
        if record.kind == "credit" and record.oid.startswith(prefix)
    ]
    if len(found) != 1:
        raise Refused(f"no credit {prefix}" if not found else f"credit id {prefix} is ambiguous")
    return found[0]


def _decide(store: Store, prefix: str, make: Callable[[Pair, PairState, Record], dict], attempts: int = 3) -> tuple:
    """Read, judge and append a confirmation or withdrawal. A conflict re-reads and judges again, so
    a decision is never written over a record it did not examine."""
    for _ in range(attempts):
        ledger = store.read()
        pair, credit = find_credit(ledger, prefix)
        chain = chain_of(ledger, pair)
        state = pair_state(pair, chain.records, time.time())
        if state.state == "malformed":
            raise Refused(f"{pair.key}: {state.problem}")
        data = make(pair, state, credit)
        try:
            return pair, store.append(pair, chain.tip, data)
        except StoreConflict:
            continue
    raise StoreUnavailable(f"credits: credit {prefix} kept changing; nothing was recorded")


def confirm(store: Store, prefix: str, *, note: str = "") -> tuple[Pair, str]:
    reviewer = store.account()

    def make(pair, state, credit):
        current = next(s for s in state.credits if s.record.oid == credit.oid)
        if same_account(reviewer, current.author):
            raise Refused(f"credit {credit.oid[:12]} was written by {reviewer}; another account must confirm it")
        if current.state == "withdrawn":
            raise Refused(f"credit {credit.oid[:12]} was withdrawn")
        return confirmation_record(credit.oid, reviewer, note=note)

    return _decide(store, prefix, make)


def withdraw(store: Store, prefix: str, reason: str) -> tuple[Pair, str]:
    by = store.account()

    def make(pair, state, credit):
        current = next(s for s in state.credits if s.record.oid == credit.oid)
        if current.state == "withdrawn":
            raise Refused(f"credit {credit.oid[:12]} is already withdrawn")
        return withdrawal_record(credit.oid, by, reason)

    return _decide(store, prefix, make)


# --- where the store is ----------------------------------------------------------------------------

FORGE_ENV = "TAUCETI_CREDIT_FORGE"


def credit_forge() -> str:
    """`github` (the default) or `forgejo`: whose shared claims repository holds credits."""
    value = os.environ.get(FORGE_ENV, "").strip().lower() or "github"
    if value not in ("github", "forgejo"):
        from .config import Die

        raise Die(f"{FORGE_ENV} must be github or forgejo, not {value!r}")
    return value


def github_store(state_dir: Path) -> Store:
    """The shared claims repository on GitHub (constants.CLAIMS), where author leases are. A worker
    whose leases resolve elsewhere (its fork, or a `CLAIM_REPO` of its own) reads it but cannot
    write to it."""
    from .constants import CLAIMS
    from .worker_sources import shared_github_environment

    def writable():
        from .github import claims_repo

        leases = claims_repo()
        if same_account(leases, CLAIMS):
            return None
        return f"this worker leases in {leases}, not in the shared claims repository {CLAIMS}"

    def account():
        from .github import _github_me

        return _github_me()

    return Store(
        f"https://github.com/{CLAIMS}",
        Path(state_dir) / "credits" / "github.git",
        name=CLAIMS,
        activate=lambda: shared_github_environment(required=False),
        writable=writable,
        account=account,
    )


def forgejo_store(state_dir: Path, source) -> Store:
    """The shared lease repository of a Forgejo source (tauceti_tools.claims.forgejo_lease_repository).
    A source that leases in its own content repository has no shared store to write to."""
    from tauceti_tools.claims import forgejo_lease_repository
    from tauceti_tools.forge import ForgeError, Incomplete
    from tauceti_tools.git_credentials import scoped_git_environment

    try:
        identity = forgejo_lease_repository(source.identity, source.api)
        env = scoped_git_environment(source.repository.forge, source.api._token)
    except (ForgeError, Incomplete, ValueError, OSError) as error:
        raise StoreUnavailable(f"credits: the Forgejo claims repository is unavailable ({error})") from None
    repository = identity.repository

    def writable():
        if repository.key == source.repository.key:
            return f"{repository.name} keeps its leases in itself; there is no shared claims repository"
        return None

    def account():
        actor = source.authenticated_actor()
        return actor.login if actor is not None else ""

    return Store(
        repository.clone_url,
        Path(state_dir) / "credits" / "forgejo.git",
        name=repository.key,
        env=env,
        writable=writable,
        account=account,
    )


def store_for(state_dir: Path, source=None) -> Store:
    """This worker's credit store: on GitHub unless TAUCETI_CREDIT_FORGE=forgejo, which uses the
    Forgejo source `source` (the round's, or the configured one when None)."""
    if credit_forge() == "github":
        return github_store(state_dir)
    if source is None or getattr(getattr(source, "repository", None), "forge", None) is None:
        from types import SimpleNamespace

        from .config import Config
        from .worker_sources import native_source

        source = native_source(SimpleNamespace(home=Config.resolve().home))
    if source.repository.forge.kind != "forgejo":
        raise StoreUnavailable("credits: TAUCETI_CREDIT_FORGE=forgejo needs a Forgejo source")
    return forgejo_store(state_dir, source)
