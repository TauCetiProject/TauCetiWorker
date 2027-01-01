"""A round's finding that its assigned section is already in the library, and the credit it records.

An authoring round assigned an item with a fingerprint may end by writing a finding file instead of
opening a pull request (`prompt_text` tells the agent how). The worker then checks the finding and
records a credit (credits.py):

    prompt_text(path)                    the assignment's bullet that offers the finding
    settle(w, item, path, roadmap_sha)   check the finding and record the credit; a Finding that says
                                         what happened, for the round's outcome
    evidence_checkout(dest)              the host's own clone of the content repository, for settling
                                         a Bubble round's finding

The inspected revision must be on the content base as the worker's checkout fetches it from the
selected content repository, after setting its `origin` back to that repository (a Bubble
round's content clone is gone, and was written by the round: its finding is checked in
`evidence_checkout` instead). Each cited commit must be in the inspected revision's history.
PR links in commit-based findings are unchecked provenance. Legacy findings verify PR landings
through the same checks that complete a list item: merged, or a verified queue landing.
A TauCeti declaration is recorded as checked only when a scan of the revision's Lean sources finds
its full name declared; otherwise it is recorded unchecked.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from . import credits
from .config import Die, log

FILE = "finding.json"
_SHA = re.compile(r"[0-9a-f]{40}")
_PR_LINK = re.compile(r"https://[A-Za-z0-9.-]+(?::[0-9]+)?/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pulls?/([1-9][0-9]{0,19})/?")
_KEYWORDS = "theorem|lemma|def|abbrev|instance|structure|class|inductive|opaque|axiom"


@dataclass(frozen=True)
class Finding:
    recorded: bool
    text: str  # the round's outcome text
    holds: bool = True  # a recorded credit keeps the section from being handed out


def prompt_text(path: str, slug: str) -> str:
    """The sub-bullet of the assignment that offers the finding, with the agent's path to the file."""
    example = (
        '{"revision": "<40-hex inspected commit>", "commits": ["<40-hex landed commit>"], '
        '"declarations": [{"name": "TauCeti.Foo.bar", "in": "TauCeti"}], '
        '"mathlib": "<optional note>", "coverage": "<which declaration covers each requirement>"}'
    )
    days = credits.LIFETIME_S // 86400
    return f"""\
  - **If `{slug}` is already in the library in full**, open no pull request. Instead write `{path}`, one JSON object `{example}`, and stop. `revision` is the commit of TauCeti `main` you inspected (`git rev-parse HEAD` in your checkout). In `commits`, cite the full SHAs of the actual landed commits from that revision's Git history, including any squashes. Do not use PR head or staging SHAs. Use `"commits": []` when citing only declarations or Mathlib material. You may add `pulls` with full HTTPS PR links for provenance, including from a different forge. `declarations` lists full names at that revision, each `in` `TauCeti` or `Mathlib`; `mathlib` describes supporting Mathlib material; `coverage` names the evidence for each requirement. The worker checks landed commits against the inspected revision and scans for the cited TauCeti declarations. A credit holds the item for {days} days, and it counts as done only once another account compares the citations with the whole section and confirms them. A section that is only partly there gets no finding: author what is missing.
"""


def _pull_number(value, url_of) -> tuple[int | None, str]:
    """A pull request number from a finding, or None and why not. A URL counts only when it is
    `url_of(number)`, the selected content repository's own address for that pull request."""
    if type(value) is int:
        return (value, "") if value > 0 else (None, f"{value} is not a pull request number")
    if isinstance(value, str):
        text = value.strip()
        if match := re.fullmatch(r"#?([1-9][0-9]*)", text):
            return int(match.group(1)), ""
        if match := re.fullmatch(r"https?://\S+/pulls?/([1-9][0-9]*)/?", text):
            number = int(match.group(1))
            own = url_of(number) if url_of is not None else ""
            if own and text.rstrip("/").casefold() == own.rstrip("/").casefold():
                return number, ""
            return None, f"{text} is not a pull request of the content repository{f' ({own} would be)' if own else ''}"
    return None, f"{value!r} is not a pull request number"


def read(path: Path, url_of=None) -> tuple[dict | None, str]:
    """The finding in `path`, normalised, or None and why not. No file is (None, ""). `url_of` gives
    the content repository's URL of a pull request number, against which a cited URL is checked."""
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
    if not isinstance(data, dict) or set(data) - {
        "revision",
        "commits",
        "pulls",
        "declarations",
        "mathlib",
        "coverage",
    }:
        return None, "the finding is not an object of revision, commits, pulls, declarations, mathlib and coverage"
    if not isinstance(data.get("revision"), str) or not _SHA.fullmatch(data["revision"]):
        return None, "the finding names no full commit as its revision"
    commits = None
    if "commits" in data:
        commits = data["commits"]
        if not isinstance(commits, list) or any(not isinstance(sha, str) or not _SHA.fullmatch(sha) for sha in commits):
            return None, "the finding's commits must be full commit SHAs"
        commits = list(dict.fromkeys(commits))

    pulls = data.get("pulls") or []
    verified_pulls = {}
    provenance = []
    if commits is None:
        if not isinstance(pulls, list):
            return None, "the finding's pulls must be a list"
        for value in pulls:
            number, why = _pull_number(value, url_of)
            if number is None:
                return None, f"the finding's pulls must be pull request numbers: {why}"
            verified_pulls[number] = {"number": number, "url": ""}
    elif not isinstance(pulls, list):
        log("roadmap: ignoring optional PR provenance because pulls is not a list")
    else:
        malformed = 0
        for value in pulls:
            url = value.strip().rstrip("/") if isinstance(value, str) else ""
            if _PR_LINK.fullmatch(url):
                provenance.append(url)
            else:
                malformed += 1
        if malformed:
            log(f"roadmap: ignoring {malformed} malformed optional PR provenance entries")
    declarations = data.get("declarations") or []
    if not isinstance(declarations, list) or not all(
        isinstance(d, dict) and set(d) <= {"name", "in"} and isinstance(d.get("name"), str) for d in declarations
    ):
        return None, "the finding's declarations must each be a name and where it is"
    named = [{"name": d["name"].strip(), "in": d.get("in", "TauCeti")} for d in declarations]
    mathlib = data.get("mathlib") or None
    if commits is not None and not (named or mathlib):
        return None, "a commit-based finding must cite declarations or Mathlib material"
    evidence = {
        "pulls": list(verified_pulls.values()),
        "declarations": named,
        "coverage": data.get("coverage"),
    }
    if mathlib is not None:
        evidence["mathlib"] = mathlib
    return {
        "revision": data["revision"],
        "commits": commits,
        "evidence": evidence,
        "provenance": list(dict.fromkeys(provenance)),
    }, ""


def pull_landed(source, number: int) -> tuple[bool | None, str]:
    """Whether pull request `number` of `source` landed on the content base: merged there, or closed
    by the queue with a verified landing; None when it cannot be read. Also its merge commit, or ""."""
    from .github import BORS_MERGED_PREFIX
    from .targets import content_base

    try:
        row = source.live_pull(number)
        if not isinstance(row, dict):
            return None, ""
        merge = row.get("merge_commit_sha")
        merge = merge if isinstance(merge, str) and _SHA.fullmatch(merge) else ""
        base = (row.get("base") or {}).get("ref")
        if base != content_base():
            return False, merge
        if row.get("merged") is True:
            return True, merge
        if row.get("state") == "closed" and str(row.get("title") or "").startswith(BORS_MERGED_PREFIX):
            verifier = getattr(source, "target_queue_landed", None)
            return (bool(verifier(number, base)) if verifier is not None else None), merge
        return False, merge
    except Exception:  # noqa: BLE001 - an unreadable pull request establishes nothing
        return None, ""


def _git(checkout: Path, *args, timeout=120) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(checkout), *args], capture_output=True, text=True, timeout=timeout)


def published_base(checkout: Path) -> str:
    """The content base's commit as the selected content repository has it now, fetched into
    `checkout` after making its `origin` that repository again; "" when it cannot be fetched. The
    agent may have repointed `origin` or rewritten its tracking refs, so neither is trusted, and the
    fetch names the repository's URL rather than `origin`: a remote with several URLs fetches from
    its first, while `repair_origin` reads its last."""
    from .agents import checkout_url, repair_origin
    from .targets import content_base

    base = content_base()
    tracking = f"refs/remotes/origin/{base}"
    try:
        if not (Path(checkout) / ".git").exists() or not repair_origin(Path(checkout)):
            return ""
        fetched = _git(checkout, "fetch", "-q", "--", checkout_url(), f"+refs/heads/{base}:{tracking}", timeout=600)
        if fetched.returncode:
            return ""
        found = _git(checkout, "rev-parse", "-q", "--verify", tracking + "^{commit}", timeout=30)
    except (OSError, subprocess.SubprocessError):
        return ""
    return found.stdout.strip() if found.returncode == 0 else ""


def evidence_checkout(dest: Path) -> Path:
    """`dest` as a clone of the content repository with no working tree, its `origin` the selected
    content repository and fetch-only; `dest` without git metadata when it cannot be made."""
    from .agents import checkout_url

    url = checkout_url()
    try:
        if (dest / ".git").is_dir() and _git(dest, "remote", "set-url", "origin", url, timeout=30).returncode == 0:
            _git(dest, "config", "remote.origin.pushurl", "no_push", timeout=30)
            return dest
        shutil.rmtree(dest, ignore_errors=True)
        dest.parent.mkdir(parents=True, exist_ok=True)
        cloned = subprocess.run(
            ["git", "clone", "-q", "--no-checkout", "--", url, str(dest)], capture_output=True, text=True, timeout=3600
        )
        if (
            cloned.returncode == 0
            and _git(dest, "config", "remote.origin.pushurl", "no_push", timeout=30).returncode == 0
        ):
            return dest
    except (OSError, subprocess.SubprocessError):
        pass
    shutil.rmtree(dest, ignore_errors=True)
    return dest


def contains(checkout: Path, ancestor: str, descendant: str) -> bool | None:
    """Whether `ancestor` is `descendant` or one of its ancestors; None when either is unknown."""
    try:
        rc = _git(
            checkout, "--no-replace-objects", "merge-base", "--is-ancestor", ancestor, descendant, timeout=120
        ).returncode
    except (OSError, subprocess.SubprocessError):
        return None
    return {0: True, 1: False}.get(rc)


_BLOCK_OPEN = re.compile(
    r"^\s*(?:(?:noncomputable|public|private)\s+)*(namespace|section|mutual)\b\s*([^\s]*)", re.MULTILINE
)
_DECLARATION = re.compile(rf"(?:^|\s)(?:{_KEYWORDS})\s+([^\s:({{\[]+)")


def _code(text: str) -> str:
    """`text` with comments and string literals blanked, keeping line breaks."""
    out, i, depth, n = [], 0, 0, len(text)
    while i < n:
        two = text[i : i + 2]
        if depth:
            if two == "/-":
                depth, i = depth + 1, i + 2
            elif two == "-/":
                depth, i = depth - 1, i + 2
            else:
                out.append("\n" if text[i] == "\n" else " ")
                i += 1
            continue
        if two == "/-":
            depth, i = 1, i + 2
        elif two == "--":
            while i < n and text[i] != "\n":
                i += 1
        elif char := re.match(r"'(?:\\.|[^\\'\n])'", text[i : i + 4]):
            out.append("' '")
            i += len(char.group(0))
        elif text[i] == '"':
            i += 1
            while i < n and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
            i += 1
            out.append('""')
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def declared_names(text: str) -> set[str]:
    """The full names a Lean source declares by a literal declaration line, under its enclosing
    `namespace` blocks. Generated names (structure fields, instances without a name) are not found.
    Each component of a qualified `namespace`, `section` or `end` name is one scope, as in Lean; from
    an `end` that does not match the innermost open scopes on, nothing more is found."""
    names: set[str] = set()
    scopes: list[tuple[str, str]] = []
    for line in _code(text).splitlines():
        stripped = line.strip()
        opened = _BLOCK_OPEN.match(line)
        if opened:
            kind, name = opened.groups()
            scopes += [(kind, part) for part in name.split(".")] if name else [(kind, "")]
            continue
        closed = re.fullmatch(r"end(?:\s+(\S+))?", stripped)
        if closed:
            parts = closed.group(1).split(".") if closed.group(1) else [""]
            if len(parts) > len(scopes) or [part for _, part in scopes[len(scopes) - len(parts) :]] != parts:
                return names
            del scopes[len(scopes) - len(parts) :]
            continue
        for match in _DECLARATION.finditer(line):
            name = match.group(1)
            if name.startswith("_root_."):
                names.add(name[len("_root_.") :])
            else:
                names.add(".".join([*(part for kind, part in scopes if kind == "namespace"), name]))
    return names


def declared(checkout: Path, revision: str, name: str) -> bool | None:
    """True when a Lean file at `revision` of `checkout` declares `name` in full; None when that
    cannot be established (no such commit, no literal declaration line, or a generated name)."""
    if not re.fullmatch(r"[^\s]+", name):
        return None
    last = re.escape(name.rsplit(".", 1)[-1])
    try:
        found = _git(
            checkout, "grep", "-l", "-E", "-e", rf"(^|[[:space:].]){last}([[:space:]:({{[]|$)", revision, "--", "*.lean"
        )
        if found.returncode != 0:
            return None
        for listed in found.stdout.splitlines():
            path = listed.split(":", 1)[1] if listed.startswith(revision + ":") else listed
            text = _git(checkout, "show", f"{revision}:{path}", timeout=60)
            if text.returncode == 0 and name in declared_names(text.stdout):
                return True
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _summary(evidence: dict) -> str:
    parts = [f"pull request {p['url'] or '#' + str(p['number'])}" for p in evidence["pulls"]]
    parts += [f"{d['name']} ({d['in']})" for d in evidence["declarations"]]
    if evidence.get("mathlib"):
        parts.append(f"Mathlib: {evidence['mathlib']}")
    return "; ".join(parts) or "no evidence"


def _report(item, recorded: bool, text: str, evidence: dict | None = None, holds: bool = True, **fields) -> Finding:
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
            holds=recorded and holds,
            evidence=evidence,
            **fields,
        )
    except Exception:  # noqa: BLE001 - reporting must not change the round's outcome
        pass
    return Finding(recorded, text, holds)


def _day(stamp) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(stamp))


def settle(w, item, path: Path, roadmap_sha: str = "", checkout: Path | None = None) -> Finding | None:
    """Check the finding the round's agent wrote at `path` for `item` against `checkout` (the
    worker's checkout by default) and record its credit. None when
    the agent wrote none. A finding that fails a check, or that cannot be recorded (a worker that
    leases outside the shared claims repository, an unreachable store), records nothing and says so in
    the returned outcome text. A recorded credit whose pair's one automatic window has ended holds
    nothing (`holds` is False), and the text says so."""
    from .worker_sources import activity_repository, current, pull_url

    pair = credits.Pair.of(item)
    if pair is None:
        return None
    finding, problem = read(path, pull_url)
    if finding is None and not problem:
        return None
    name = f"{item.area}/{item.slug}"
    if finding is None:
        return _report(item, False, f"roadmap: {name}: {problem}; no credit was recorded")
    evidence = finding["evidence"]
    revision = finding["revision"]
    checkout = w.cfg.checkout if checkout is None else checkout
    published = published_base(checkout)
    on_base = contains(checkout, revision, published) if published else None
    if on_base is not True:
        why = (
            "the worker's checkout does not know the content base"
            if not published
            else f"it is not on the content base (at {published[:12]}) as the worker's checkout fetches it"
        )
        text = f"roadmap: {name} named as already in the library at {revision[:12]}, but {why}; no credit was recorded"
        return _report(item, False, text, evidence)
    commits = finding["commits"]
    for sha in commits or ():
        try:
            obj = _git(checkout, "--no-replace-objects", "cat-file", "-t", sha, timeout=30)
            on_revision = obj.returncode == 0 and obj.stdout.strip() == "commit" and contains(checkout, sha, revision)
        except (OSError, subprocess.SubprocessError):
            on_revision = False
        if on_revision is not True:
            text = (
                f"roadmap: {name}: commit {sha[:12]} is not a landed commit in the inspected revision "
                f"{revision[:12]}; no credit was recorded"
            )
            return _report(item, False, text, evidence)
    for pull in evidence["pulls"]:
        pull["url"] = pull_url(pull["number"])
        landed, merge = pull_landed(w.gh, pull["number"])
        if landed is not True:
            why = "could not be read" if landed is None else "has not landed on the content base"
            text = f"roadmap: {name} named as already in the library, but {pull['url']} {why}; no credit was recorded"
            return _report(item, False, text, evidence)
        if merge and contains(checkout, merge, revision) is False:
            text = (
                f"roadmap: {name} named as already in the library at {revision[:12]}, but {pull['url']} landed "
                f"after it ({merge[:12]}); no credit was recorded"
            )
            return _report(item, False, text, evidence)
    for declaration in evidence["declarations"]:
        found = declared(checkout, revision, declaration["name"]) if declaration["in"] == "TauCeti" else None
        declaration["checked"] = found is True
    problem = credits.check_evidence(evidence)
    if problem:
        return _report(item, False, f"roadmap: {name}: {problem}; no credit was recorded", evidence)
    if commits is not None:
        # The v1 auditor reads a prefix of coverage and treats ledger pulls as verified landings.
        verified = (
            "Worker verified landed commits: " + ", ".join(commits)
            if commits
            else "Worker verified no landed commit SHAs for this finding."
        )
        coverage = f"{verified}\n\nAgent coverage:\n{evidence['coverage']}"
        limit = credits.MAX_COVERAGE_LENGTH
        if len(coverage) > limit:
            text = (
                f"roadmap: {name}: coverage with commit verification exceeds {limit} characters; no credit was recorded"
            )
            return _report(item, False, text, evidence)
        if finding["provenance"]:
            links = "\n\nPR links (unchecked provenance):\n" + "\n".join(finding["provenance"])
            if len(coverage) + len(links) <= limit:
                coverage += links
            else:
                log("roadmap: omitting optional PR provenance to fit the credit coverage limit")
        evidence["coverage"] = coverage
    try:
        store = credits.store_for(w.cfg.state, current())
        why = store.why_not_writable()
        if why is None:
            data = credits.credit_record(
                pair,
                repository=activity_repository(),
                revision=revision,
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
    head = (
        f"roadmap: {name} is already in the library ({_summary(evidence)}); credit {oid[:12]} recorded in {store.name}"
    )
    try:
        state = credits.pair_state(pair, credits.chain_of(store.read(), pair).records, time.time())
    except (credits.StoreUnavailable, Die) as error:
        text = f"{head}; whether it holds the section could not be read back ({error})"
        return _report(item, True, text, evidence, credit=oid, store=store.name)
    if state.state == "live":
        text = f"{head}, holding the section until {_day(state.window_end)} unless another account confirms it"
        return _report(item, True, text, evidence, credit=oid, store=store.name, pair_state=state.state)
    if state.state == "confirmed":
        text = f"{head}; the section is already done by a confirmed credit"
    elif state.window_end is not None and state.state != "malformed":
        text = (
            f"{head}; the section's one automatic window ended on {_day(state.window_end)}, so this credit holds "
            f"nothing and waits for another account to confirm it"
        )
    else:
        text = f"{head}; the section's credits are {state.state}{f' ({state.problem})' if state.problem else ''}"
    return _report(item, True, text, evidence, holds=False, credit=oid, store=store.name, pair_state=state.state)
