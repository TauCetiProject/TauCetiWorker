"""Park a finished roadmap commit that a local source guard blocked, and resume it once it passes.

A roadmap round is all-or-nothing: `prepare_checkout` discards whatever the previous round left
unpushed. That is right for unfinished work, but wrong for one case seen in production. On 3 and
4 Dec 2026 two rounds finished their mathematics (whole-library build and local axiom check green)
and then could not push, because the installed TauCetiTools source guard rejected
`set_option doc.verso true` in `TauCeti/Algebra/Lie/FullCartan.lean`, a line already on main
that the repository permits. "Never push red" is the correct rule, so each agent kept its commit
somewhere ad hoc, released its claim and stopped; nothing ever came back to that work, and each
round had cost two to three hours of subscription quota. After the guard was fixed, the same
commits verified cleanly.

This module gives that situation a narrow, checked path instead:

- `capture` runs on the host after an ordinary roadmap round that published nothing and whose
  agent left a PR body in the round's handoff directory. It keeps the commit only when the host can
  see the failure is outside the change: exactly one commit on the round's base, touching only
  library files, carrying exactly one target marker, and the cheap `sources` phase of the shared
  local checks (seconds; no build) fails citing only files the commit does not change. That is evidence of
  an unchanged diagnostic location, not proof of causality; it is enough because resuming still
  needs the full local verification to pass.
- `candidates` lists parked records, retiring expired or exhausted ones to `expired/` (never
  deleting retained work), and rate-limits rechecks.
- The worker (`work_units.resume_parked_roadmap`) applies a record's patch on fresh main, reruns
  the same `sources` phase, and only when it now passes and the target is neither open, landed nor
  claimed, launches a short agent session with prompts/roadmap-resume.md, which runs the full local
  verification and publishes through the normal wrappers. `settle` removes the record once its
  branch is published.

No gate is relaxed: parking never publishes anything, and a resumed commit must pass every phase
of the local verification, then CI, like any other PR.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from .runtime_status import atomic_json
from .targets import marker_keys

SCHEMA = "tauceti-roadmap-parked/v1"
MAX_AGE_S = 7 * 86400  # a week of main moving on is long enough; older records go to manual recovery
MAX_LAUNCHES = 2  # agent sessions spent resuming one record; gate rechecks themselves are free
RECHECK_S = 3600  # how often a still-blocked record's guard is rechecked (a few seconds each time)
SOURCES_TIMEOUT_S = 900
LIBRARY_PREFIX = "TauCeti/"
# The source guards cite `<path>:<line>: ...` (check_source_options, check-imports) or raise
# `local-checks: <path>: ...` (the roadmap/review import boundary).
_CITED = re.compile(r"^(?:local-checks: )?(?P<path>[^\s:][^:\n]*\.lean)(?::\d+)?: ")
# What a failing `sources` run prints besides its findings.
_PROGRESS = ("scope: ", "check-imports: all local imports exist")
# How `git am --3way` reports a patch that no longer fits, as opposed to a lock, disk or identity error.
_CONFLICT = re.compile(
    r"patch does not apply|patch failed|Failed to merge|CONFLICT|could not build fake ancestor", re.I
)


def root(state: Path) -> Path:
    return Path(state) / "roadmap-parking"


def handoff_dir(state: Path) -> Path:
    """Where this round's agent leaves `body.md` (and optionally `reason.txt`) to ask for parking."""
    return root(state) / "handoff"


def reset_handoff(state: Path) -> Path:
    """An empty handoff for a new round, so a stale request can never be captured twice."""
    path = handoff_dir(state)
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True, exist_ok=True)
    return path


@dataclass
class Parked:
    path: Path
    record: dict

    @property
    def key(self) -> tuple[str, str]:
        return self.record["focus"], self.record["id"]

    @property
    def patch(self) -> Path:
        return self.path / "change.patch"

    @property
    def body(self) -> Path:
        return self.path / "body.md"

    def save(self) -> None:
        atomic_json(self.path / "record.json", self.record)


def _git(checkout: Path, *args, check=True, env=None) -> str:
    result = subprocess.run(["git", "-C", str(checkout), *args], capture_output=True, text=True, check=False, env=env)
    if check and result.returncode:
        raise subprocess.CalledProcessError(result.returncode, args, result.stdout, result.stderr)
    return result.stdout.strip()


def sources_check(checkout: Path, base: str, *, runner=subprocess.run) -> tuple[int, str]:
    """Run only the `sources` phase of the shared local checks (import, option and boundary guards;
    Lean's header parser at most, no build) against `base`, as the agent's `verify` would have. Returns (exit, output).

    The host calls TauCetiTools in isolated mode (`-I`), not through `tauceti-local-checks`, whose
    `python -c` child would put the checkout first on `sys.path`: an agent-written module there must
    not be able to stand in for the installed checks."""
    argv = [
        sys.executable,
        "-I",
        "-c",
        "import sys; from tauceti_tools.templates import run_script; raise SystemExit(run_script('local_checks.py', sys.argv[1:]))",
        "sources",
        "--policy",
        "ordinary",
        "--base",
        base,
    ]
    env = {**os.environ, "TAUCETI_PROJECT_ROOT": str(checkout)}
    try:
        result = runner(
            argv, cwd=checkout, env=env, capture_output=True, text=True, timeout=SOURCES_TIMEOUT_S, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return 75, f"sources check could not run: {error}"
    return result.returncode, (result.stdout or "") + (result.stderr or "")


def guard_findings(output: str, checkout: Path) -> set[str] | None:
    """Library files the guard output names, relative to the checkout, or None when any line of the
    output is not a recognized guard finding or progress line (a mixed or unexpected failure)."""
    cited = set()
    top = Path(checkout).resolve()
    for line in output.splitlines():
        if not line.strip() or line.startswith(_PROGRESS):
            continue
        match = _CITED.match(line)
        if match is None:
            return None
        path = Path(match["path"])
        try:
            relative = (path.resolve() if path.is_absolute() else (top / path).resolve()).relative_to(top)
        except ValueError:
            return None  # a finding outside the checkout is not a library-source finding
        cited.add(relative.as_posix())
    return cited


def _changed(checkout: Path, base: str) -> list[str]:
    """Paths the commit changes, unquoted (`-z`), so non-ASCII names compare with guard output."""
    raw = subprocess.run(
        ["git", "-C", str(checkout), "diff", "--name-only", "--no-renames", "-z", base, "HEAD"],
        capture_output=True,
        check=True,
    ).stdout
    return [os.fsdecode(p) for p in raw.split(b"\0") if p]


def _exists(checkout: Path, base: str, path: str) -> bool:
    return (
        subprocess.run(["git", "-C", str(checkout), "cat-file", "-e", f"{base}:{path}"], capture_output=True).returncode
        == 0
    )


def capture(
    state: Path,
    checkout: Path,
    base: str,
    *,
    wid: str,
    area: str,
    repository: str,
    runner=subprocess.run,
    now=None,
) -> tuple[Parked | None, str]:
    """Retain this round's blocked commit if the request is valid. Returns (record, reason)."""
    handoff = handoff_dir(state)
    body_file = handoff / "body.md"
    if not body_file.is_file():
        return None, "no parking request"
    try:
        branch = _git(checkout, "symbolic-ref", "--short", "HEAD")
        head = _git(checkout, "rev-parse", "HEAD")
        parents = _git(checkout, "rev-list", "--parents", "-n", "1", "HEAD").split()[1:]
        dirty = _git(checkout, "status", "--porcelain", "--untracked-files=all")
        changed = _changed(checkout, base)
    except (OSError, subprocess.CalledProcessError) as error:
        return None, f"cannot read the checkout ({error})"
    if not (branch.startswith("roadmap/") and branch.endswith(f"-{wid}")):
        return None, f"HEAD is on {branch!r}, not this worker's roadmap/<slug>-{wid} branch"
    if parents != [base]:
        return None, "the branch is not exactly one commit on this round's base"
    if dirty:
        return None, "the checkout has uncommitted or untracked changes"
    if not changed or any(not p.startswith(LIBRARY_PREFIX) for p in changed):
        return None, f"the commit must change only {LIBRARY_PREFIX} files"
    body = body_file.read_text(errors="replace")
    keys = marker_keys(body)[0]
    if len(keys) != 1:
        return None, f"the PR body needs exactly one tauceti-target marker (found {len(keys)})"
    (focus, ident) = next(iter(keys))
    rc, output = sources_check(checkout, base, runner=runner)
    if rc == 0:
        return None, "the sources guard passes; nothing is blocking this commit"
    if rc == 75:
        return None, "the sources guard could not run (resources or environment); not parking"
    cited = guard_findings(output, checkout)
    if cited is None:
        return None, "the sources guard printed something other than library-file findings"
    if not cited:
        return None, "the sources guard failed without naming a library file"
    if inside := sorted(cited & set(changed)):
        return None, f"the sources guard cites files this commit changes: {', '.join(inside)}"
    untracked = [p for p in sorted(cited) if not p.startswith(LIBRARY_PREFIX) or not _exists(checkout, base, p)]
    if untracked:
        return (
            None,
            f"the sources guard cites files that are not tracked library files on the base: {', '.join(untracked)}",
        )
    now = time.time() if now is None else now
    record = dict(
        schema=SCHEMA,
        id=ident,
        focus=focus,
        area=area,
        repository=repository,
        worker=wid,
        branch=branch,
        base=base,
        head=head,
        changed=changed,
        blocked_by=dict(phase="sources", cited=sorted(cited), excerpt=output[-2000:]),
        reason=(handoff / "reason.txt").read_text(errors="replace")[:500] if (handoff / "reason.txt").is_file() else "",
        created_at=now,
        checked_at=now,
        launches=0,
    )
    parked_dir = root(state) / "parked"
    parked_dir.mkdir(parents=True, exist_ok=True)
    final = parked_dir / f"{int(now)}-{uuid.uuid4().hex[:8]}"
    with tempfile.TemporaryDirectory(prefix=".pending-", dir=parked_dir) as tmp:
        staged = Path(tmp) / "record"
        staged.mkdir()
        patch = _git(checkout, "format-patch", "-1", "--stdout", "--binary", "HEAD")
        (staged / "change.patch").write_text(patch + "\n")
        (staged / "body.md").write_text(body)
        atomic_json(staged / "record.json", record)
        os.replace(staged, final)
    shutil.rmtree(handoff, ignore_errors=True)
    return Parked(final, record), f"parked {focus}/{ident} ({head[:12]}), blocked by {', '.join(sorted(cited))}"


def _load(path: Path) -> Parked | None:
    try:
        record = json.loads((path / "record.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("schema") != SCHEMA or not (path / "change.patch").is_file():
        return None
    return Parked(path, record)


def retire(parked: Parked, reason: str) -> Path:
    """Move a record out of rotation, keeping it for manual recovery."""
    parked.record.update(retired_at=time.time(), retired_because=reason)
    parked.save()
    expired = parked.path.parent.parent / "expired"
    expired.mkdir(parents=True, exist_ok=True)
    target = expired / parked.path.name
    os.replace(parked.path, target)
    parked.path = target
    return target


def candidates(state: Path, *, now=None, log=lambda _m: None) -> list[Parked]:
    """Parked records due for a gate recheck, oldest first. Expired or exhausted ones are retired."""
    now = time.time() if now is None else now
    found = []
    parked_dir = root(state) / "parked"
    for path in sorted(parked_dir.iterdir()) if parked_dir.is_dir() else ():
        if path.name.startswith(".") or not path.is_dir():
            continue
        parked = _load(path)
        if parked is None:
            continue
        if now - float(parked.record.get("created_at", 0)) > MAX_AGE_S:
            log(
                f"roadmap parking: {parked.record['focus']}/{parked.record['id']} expired; kept at {retire(parked, 'expired')}"
            )
            continue
        if int(parked.record.get("launches", 0)) >= MAX_LAUNCHES:
            log(
                f"roadmap parking: {parked.record['focus']}/{parked.record['id']} exhausted; kept at {retire(parked, 'exhausted')}"
            )
            continue
        if now - float(parked.record.get("checked_at", 0)) < RECHECK_S:
            continue
        found.append(parked)
    return found


def resume_branch(checkout: Path, parked: Parked) -> str:
    """A branch name no local ref holds yet: the original name first, then `-r<N>` per attempt,
    inserted before the worker suffix so per-worker attribution still matches. Neither a create-only
    push nor branch creation can then clobber an earlier attempt."""
    original = parked.record["branch"]
    suffix = f"-{parked.record.get('worker', '')}"
    stem = original[: -len(suffix)] if suffix != "-" and original.endswith(suffix) else original
    tail = suffix if stem != original else ""
    attempt = int(parked.record.get("launches", 0)) + 1
    while True:
        name = original if attempt == 1 else f"{stem}-r{attempt}{tail}"
        if not _ref(checkout, name):
            return name
        attempt += 1


def _ref(checkout: Path, branch: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", str(checkout), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"]
        ).returncode
        == 0
    )


class Unavailable(Exception):
    """Local git trouble unrelated to the record (identity, checkout); retry later, keep the record."""


def head_state(checkout: Path) -> tuple[str | None, str]:
    """(attached branch or None when detached, HEAD commit): what `restore` must put back."""
    branch = _git(checkout, "symbolic-ref", "-q", "--short", "HEAD", check=False) or None
    return branch, _git(checkout, "rev-parse", "HEAD")


def apply(checkout: Path, parked: Parked) -> bool:
    """Apply the kept commit on the prepared HEAD, detached, so no branch moves. False when the patch
    no longer applies (a conflict); Unavailable for local trouble that says nothing about the patch."""
    if subprocess.run(["git", "-C", str(checkout), "var", "GIT_COMMITTER_IDENT"], capture_output=True).returncode:
        raise Unavailable("git has no committer identity in this checkout")
    try:
        _git(checkout, "checkout", "-q", "--detach")
    except (OSError, subprocess.CalledProcessError) as error:
        raise Unavailable(f"cannot detach the checkout ({error})") from error
    result = subprocess.run(
        ["git", "-C", str(checkout), "am", "-q", "--3way", str(parked.patch)], capture_output=True, text=True
    )
    if result.returncode == 0:
        return True
    _git(checkout, "am", "--abort", check=False)
    if _CONFLICT.search(result.stdout + result.stderr):
        return False
    raise Unavailable(
        f"git am failed for a reason other than a conflict: {(result.stderr or result.stdout).strip()[-300:]}"
    )


def restore(checkout: Path, state: tuple[str | None, str]) -> None:
    """Put the checkout back exactly as prepared; raise Unavailable if that cannot be confirmed."""
    branch, head = state
    try:
        rebase_apply = Path(_git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "rebase-apply"))
        if rebase_apply.exists():
            _git(checkout, "am", "--abort")
        _git(checkout, "checkout", "-q", "-f", *(("--detach", head) if branch is None else (branch,)))
        _git(checkout, "clean", "-fdxq", "-e", ".lake")
        dirty = _git(checkout, "status", "--porcelain")
        restored = head_state(checkout)
    except (OSError, subprocess.CalledProcessError) as error:
        raise Unavailable(f"could not restore the prepared checkout after a parked-commit recheck ({error})") from error
    if restored != state or dirty or rebase_apply.exists():
        raise Unavailable("could not restore the prepared checkout after a parked-commit recheck")


def start_branch(checkout: Path, parked: Parked) -> str:
    """Create the resumption's branch at the applied commit (never resetting an existing one)."""
    name = resume_branch(checkout, parked)
    _git(checkout, "checkout", "-q", "-b", name)
    parked.record["resume_branch"] = name
    parked.save()
    return name


def mark_checked(parked: Parked, *, now=None) -> None:
    parked.record["checked_at"] = time.time() if now is None else now
    parked.save()


def mark_launch(parked: Parked, *, now=None) -> None:
    """Count the launch just before the agent starts, so a crash mid-round still uses up an attempt."""
    parked.record.update(
        launches=int(parked.record.get("launches", 0)) + 1, launched_at=time.time() if now is None else now
    )
    parked.save()


def settle(parked: Parked, published: dict | None, *, log=lambda _m: None) -> None:
    """After a resumption: once its branch is published, move the record to `expired/` (kept, since a
    push can succeed while opening the PR fails); otherwise keep it for another try while any remain."""
    branch = parked.record.get("resume_branch")
    name = f"{parked.record['focus']}/{parked.record['id']}"
    if published and branch in published:
        log(f"roadmap parking: {name} published as {branch}; record kept at {retire(parked, 'published')}")
        return
    if int(parked.record.get("launches", 0)) >= MAX_LAUNCHES:
        log(f"roadmap parking: {name} not published after {MAX_LAUNCHES} tries; kept at {retire(parked, 'exhausted')}")
