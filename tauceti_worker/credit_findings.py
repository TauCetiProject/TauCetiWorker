"""A round's finding that its assigned section is already in the library, and the credit it records.

An authoring round assigned an item with a fingerprint may end by writing a finding file instead of
opening a pull request (`prompt_text` tells the agent how). The worker then checks the finding and
records a credit (credits.py):

    prompt_text(path)                    the assignment's bullet that offers the finding
    settle(w, item, path, roadmap_sha)   check the finding and record the credit; a Finding that says
                                         what happened, for the round's outcome

Each named pull request must have landed on the content base (the same checks that complete a list
item: merged, or a verified queue landing). Each named TauCeti declaration must be declared at the
named revision when the worker's checkout has that commit; otherwise it is recorded as unchecked.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from . import credits
from .config import log

FILE = "finding.json"
_SHA = re.compile(r"[0-9a-f]{40}")
_KEYWORDS = "theorem|lemma|def|abbrev|instance|structure|class|inductive|opaque|axiom"


@dataclass(frozen=True)
class Finding:
    recorded: bool
    text: str  # the round's outcome text


def prompt_text(path: str, slug: str) -> str:
    """The sub-bullet of the assignment that offers the finding, with the agent's path to the file."""
    example = (
        '{"revision": "<40-hex commit>", "pulls": [1234], '
        '"declarations": [{"name": "TauCeti.Foo.bar", "in": "TauCeti"}], '
        '"mathlib": "<optional note>", "coverage": "<which declaration covers each requirement>"}'
    )
    days = credits.LIFETIME_S // 86400
    return f"""\
  - **If `{slug}` is already in the library in full**, open no pull request. Instead write `{path}`, one JSON object `{example}`, and stop. `revision` is the commit of TauCeti `main` you inspected (`git rev-parse HEAD` in your checkout); `pulls` are pull requests merged into TauCeti `main`; `declarations` are full names declared at that revision, each `in` `TauCeti` or `Mathlib`; `mathlib` describes Mathlib material that covers it, when that is the evidence; `coverage` takes the section's requirements one by one (statements, hypotheses, constructions) and names what covers each. The worker checks that each pull request landed and each TauCeti declaration exists, and records a credit: the section is not handed out again for {days} days, and it counts as done only once another account compares your citations with the whole section and confirms them. A section that is only partly there gets no finding: author what is missing.
"""


def _pull_number(value) -> int | None:
    if type(value) is int:
        return value if value > 0 else None
    if isinstance(value, str):
        match = re.fullmatch(r"#?([1-9][0-9]*)", value.strip()) or re.fullmatch(
            r"https://\S+/pulls?/([1-9][0-9]*)/?", value.strip()
        )
        if match:
            return int(match.group(1))
    return None


def read(path: Path) -> tuple[dict | None, str]:
    """The finding in `path`, normalised, or None and why not. No file is (None, "")."""
    try:
        raw = Path(path).read_text()
    except FileNotFoundError:
        return None, ""
    except (OSError, UnicodeDecodeError) as error:
        return None, f"the finding file is unreadable ({error})"
    try:
        data = json.loads(raw)
    except ValueError:
        return None, "the finding file is not JSON"
    if not isinstance(data, dict) or set(data) - {"revision", "pulls", "declarations", "mathlib", "coverage"}:
        return None, "the finding is not an object of revision, pulls, declarations, mathlib and coverage"
    if not isinstance(data.get("revision"), str) or not _SHA.fullmatch(data["revision"]):
        return None, "the finding names no full commit as its revision"
    pulls = data.get("pulls") or []
    numbers = [_pull_number(p) for p in pulls] if isinstance(pulls, list) else [None]
    if None in numbers:
        return None, "the finding's pulls must be pull request numbers"
    declarations = data.get("declarations") or []
    if not isinstance(declarations, list) or not all(
        isinstance(d, dict) and set(d) <= {"name", "in"} and isinstance(d.get("name"), str) for d in declarations
    ):
        return None, "the finding's declarations must each be a name and where it is"
    named = [{"name": d["name"].strip(), "in": d.get("in", "TauCeti")} for d in declarations]
    mathlib = data.get("mathlib") or None
    evidence = {
        "pulls": [{"number": n, "url": ""} for n in dict.fromkeys(numbers)],
        "declarations": named,
        "coverage": data.get("coverage"),
    }
    if mathlib is not None:
        evidence["mathlib"] = mathlib
    return {"revision": data["revision"], "evidence": evidence}, ""


def pull_landed(source, number: int) -> bool | None:
    """Whether pull request `number` of `source` landed on the content base: merged there, or closed
    by the queue with a verified landing. None when it cannot be read."""
    from .github import BORS_MERGED_PREFIX
    from .targets import content_base

    try:
        row = source.live_pull(number)
        if not isinstance(row, dict):
            return None
        base = (row.get("base") or {}).get("ref")
        if base != content_base():
            return False
        if row.get("merged") is True:
            return True
        if row.get("state") == "closed" and str(row.get("title") or "").startswith(BORS_MERGED_PREFIX):
            verifier = getattr(source, "target_queue_landed", None)
            return bool(verifier(number, base)) if verifier is not None else None
        return False
    except Exception:  # noqa: BLE001 - an unreadable pull request establishes nothing
        return None


def declared(checkout: Path, revision: str, name: str) -> bool | None:
    """Whether `name`'s last component is declared in a Lean file at `revision` of `checkout`; None
    when the checkout does not have that commit."""
    git = ["git", "-C", str(checkout)]
    try:
        if subprocess.run([*git, "cat-file", "-e", revision + "^{commit}"], capture_output=True, timeout=30).returncode:
            return None
        last = re.escape(name.rsplit(".", 1)[-1])
        pattern = rf"({_KEYWORDS})[[:space:]]+([^[:space:]]*\.)?{last}([[:space:]]|:|$)"
        found = subprocess.run(
            [*git, "grep", "-q", "-E", "-e", pattern, revision, "--", "*.lean"], capture_output=True, timeout=120
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return {0: True, 1: False}.get(found.returncode)


def _summary(evidence: dict) -> str:
    parts = [f"pull request {p['url'] or '#' + str(p['number'])}" for p in evidence["pulls"]]
    parts += [f"{d['name']} ({d['in']})" for d in evidence["declarations"]]
    if evidence.get("mathlib"):
        parts.append(f"Mathlib: {evidence['mathlib']}")
    return "; ".join(parts) or "no evidence"


def _report(item, recorded: bool, text: str, evidence: dict | None = None, **fields) -> Finding:
    log(text)
    try:
        from . import activity

        activity.emit(
            "credit_finding",
            round_id=os.environ.get("TAUCETI_ACTIVITY_ROUND_ID"),
            focus=item.area,
            id=item.slug,
            fp=item.fp,
            fp_rule=item.fp_rule,
            recorded=recorded,
            evidence=evidence,
            **fields,
        )
    except Exception:  # noqa: BLE001 - reporting must not change the round's outcome
        pass
    return Finding(recorded, text)


def settle(w, item, path: Path, roadmap_sha: str = "") -> Finding | None:
    """Check the finding the round's agent wrote at `path` for `item` and record its credit. None when
    the agent wrote none. A finding that fails a check, or that cannot be recorded (a worker that
    leases outside the shared claims repository, an unreachable store), records nothing and says so in
    the returned outcome text."""
    from .worker_sources import activity_repository, current, pull_url

    pair = credits.Pair.of(item)
    if pair is None:
        return None
    finding, problem = read(path)
    if finding is None and not problem:
        return None
    name = f"{item.area}/{item.slug}"
    if finding is None:
        return _report(item, False, f"roadmap: {name}: {problem}; no credit was recorded")
    evidence = finding["evidence"]
    for pull in evidence["pulls"]:
        pull["url"] = pull_url(pull["number"])
        landed = pull_landed(w.gh, pull["number"])
        if landed is not True:
            why = "could not be read" if landed is None else "has not landed on the content base"
            text = f"roadmap: {name} named as already in the library, but {pull['url']} {why}; no credit was recorded"
            return _report(item, False, text, evidence)
    for declaration in evidence["declarations"]:
        found = (
            declared(w.cfg.checkout, finding["revision"], declaration["name"])
            if declaration["in"] == "TauCeti"
            else None
        )
        if found is False:
            text = (
                f"roadmap: {name} named as already in the library, but {declaration['name']} is not declared at "
                f"{finding['revision'][:12]}; no credit was recorded"
            )
            return _report(item, False, text, evidence)
        declaration["checked"] = found is True
    problem = credits.check_evidence(evidence)
    if problem:
        return _report(item, False, f"roadmap: {name}: {problem}; no credit was recorded", evidence)
    try:
        store = credits.store_for(w.cfg.state, current())
        why = store.why_not_writable()
        if why is None:
            data = credits.credit_record(
                pair,
                repository=activity_repository(),
                revision=finding["revision"],
                evidence=evidence,
                author=store.account(),
                worker=w.cfg.wid,
                roadmap_sha=roadmap_sha,
            )
            oid = credits.record_credit(store, pair, data)
    except (credits.StoreUnavailable, credits.NotWritable, ValueError) as error:
        why = str(error)
    except Exception as error:  # noqa: BLE001 - e.g. a Die from the store's settings
        why = f"{type(error).__name__}: {error}"
    if why is not None:
        text = (
            f"roadmap: {name} is already in the library ({_summary(evidence)}; coverage: {evidence['coverage']}), "
            f"but no credit was recorded: {why}"
        )
        return _report(item, False, text, evidence, reason=why)
    until = time.strftime("%Y-%m-%d", time.gmtime(data["expires_at"]))
    text = (
        f"roadmap: {name} is already in the library ({_summary(evidence)}); credit {oid[:12]} recorded in "
        f"{store.name}, holding the section until {until} unless another account confirms it"
    )
    return _report(item, True, text, evidence, credit=oid, store=store.name)
