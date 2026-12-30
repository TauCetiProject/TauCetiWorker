"""Park a finished roadmap commit blocked by a local source guard, and resume it once that guard passes.

Capture stores exact library file snapshots. Resume rebuilds those snapshots with Git plumbing
only when every captured path still matches its recorded base blob. See docs/roadmap-parking.md.
"""

from __future__ import annotations

import hashlib
import json
import math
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
from .targets import _markers, valid_target_slug

SCHEMA = "tauceti-roadmap-parked/v2"
MAX_AGE_S = 7 * 86400
MAX_LAUNCHES = 2
RECHECK_S = 3600
SOURCES_TIMEOUT_S = 900
LIBRARY_PREFIX = "TauCeti/"
WILDCARDS = frozenset({"", "any", "auto"})
_AREA = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_RECORD_DIR = re.compile(r"^\d+-[0-9a-f]{8}$")
_RECORD_STRINGS = ("repository", "worker", "branch", "base", "head")
_OBJECT_ID = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_MAX_TIMESTAMP = 1e12
_MAX_DEPTH = 32
_CITED = re.compile(r"^(?:local-checks: )?(?P<path>[^\s:][^:\n]*\.lean)(?::\d+)?: ")
_PROGRESS = ("scope: ", "check-imports: all local imports exist")
_FILE_MODES = frozenset({"100644", "100755", "120000"})
_GIT = (
    "git",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.attributesFile=/dev/null",
    "-c",
    "core.quotepath=false",
)


def root(state: Path) -> Path:
    return Path(state) / "roadmap-parking"


def handoff_dir(state: Path) -> Path:
    return root(state) / "handoff"


def reset_handoff(state: Path) -> Path:
    path = handoff_dir(state)
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True, exist_ok=True)
    return path


def prepare_handoff(state: Path, token: str) -> Path | None:
    if not token or "/" in token or token in {".", ".."}:
        return None
    path = handoff_dir(state) / token
    try:
        if path.exists():
            shutil.rmtree(path)
        path.mkdir(parents=True, exist_ok=False)
        return None if any(path.iterdir()) else path
    except OSError:
        return None


def concrete_area(value: object) -> str | None:
    if isinstance(value, str) and value not in WILDCARDS and _AREA.fullmatch(value):
        return value
    return None


def release_handoff(path: Path | None) -> None:
    try:
        if path is not None and path.is_dir() and not any(path.iterdir()):
            path.rmdir()
            if path.parent.is_dir() and not any(path.parent.iterdir()):
                path.parent.rmdir()
    except OSError:
        return


def bounded_timestamp(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return False
    return math.isfinite(number) and 0 <= number <= _MAX_TIMESTAMP


def _encodable(value: object) -> bool:
    try:
        return isinstance(value, str) and bool(value) and bool(value.encode("utf-8", "surrogateescape") or True)
    except UnicodeEncodeError:
        return False


def _too_deep(value: object, depth: int = 0) -> bool:
    if depth > _MAX_DEPTH:
        return True
    if isinstance(value, dict):
        return any(_too_deep(item, depth + 1) for item in value.values())
    if isinstance(value, list):
        return any(_too_deep(item, depth + 1) for item in value)
    return False


@dataclass
class Parked:
    path: Path
    record: dict

    @property
    def key(self) -> tuple[str, str]:
        return self.record["focus"], self.record["id"]

    @property
    def message(self) -> Path:
        return self.path / "message.txt"

    @property
    def body(self) -> Path:
        return self.path / "body.md"

    def blob(self, index: int) -> Path:
        return self.path / "files" / f"{index:04d}"

    def save(self) -> None:
        try:
            atomic_json(self.path / "record.json", self.record)
        except RecursionError as error:
            raise OSError("cannot serialize parking record") from error


def _env(env=None) -> dict:
    merged = {**os.environ, "GIT_ATTR_NOSYSTEM": "1", **(env or {})}
    return merged


def _run(checkout: Path, *args, env=None, data=None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [*_GIT, "-C", str(checkout), *args], capture_output=True, check=False, env=_env(env), input=data
    )


def _git(checkout: Path, *args, check=True, env=None) -> str:
    result = _run(checkout, *args, env=env)
    if check and result.returncode:
        stdout = result.stdout.decode("utf-8", "surrogateescape")
        stderr = result.stderr.decode("utf-8", "surrogateescape")
        raise subprocess.CalledProcessError(result.returncode, args, stdout, stderr)
    return result.stdout.decode("utf-8", "surrogateescape").strip()


def _git_bytes(checkout: Path, *args, env=None, data=None) -> bytes:
    result = _run(checkout, *args, env=env, data=data)
    if result.returncode:
        raise subprocess.CalledProcessError(result.returncode, args, result.stdout, result.stderr)
    return result.stdout


def sources_check(checkout: Path, base: str, *, runner=subprocess.run) -> tuple[int, str]:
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
    env = {**os.environ, "TAUCETI_PROJECT_ROOT": str(checkout), "GIT_ATTR_NOSYSTEM": "1"}
    try:
        result = runner(
            argv, cwd=checkout, env=env, capture_output=True, text=True, timeout=SOURCES_TIMEOUT_S, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return 75, f"sources check could not run: {error}"
    return result.returncode, (result.stdout or "") + (result.stderr or "")


def guard_findings(output: str, checkout: Path) -> set[str] | None:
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
            return None
        cited.add(relative.as_posix())
    return cited


def _tree(checkout: Path, rev: str) -> dict[str, tuple[str, str, str]]:
    """path -> (mode, type, oid) from `ls-tree -r -z`, never from a porcelain diff."""
    raw = _git_bytes(checkout, "ls-tree", "-r", "-z", rev)
    entries = {}
    for item in raw.split(b"\0"):
        if not item:
            continue
        meta, path = item.split(b"\t", 1)
        mode, kind, oid = meta.decode("ascii").split()
        entries[os.fsdecode(path)] = (mode, kind, oid)
    return entries


def _exists(checkout: Path, base: str, path: str) -> bool:
    return _run(checkout, "cat-file", "-e", f"{base}:{path}").returncode == 0


def _commit_message(checkout: Path, head: str) -> bytes:
    raw = _git_bytes(checkout, "cat-file", "commit", head)
    parts = raw.split(b"\n\n", 1)
    return parts[1] if len(parts) == 2 else b""


def snapshot_digest(entries: list[dict], blobs: list[bytes | None], message: bytes) -> str:
    digest = hashlib.sha256()
    for entry, blob in zip(entries, blobs, strict=True):
        digest.update(entry["path"].encode("utf-8", "surrogateescape"))
        digest.update(b"\0")
        digest.update(str(entry["base"]).encode())
        digest.update(b"\0")
        digest.update(str(entry.get("base_mode", "absent")).encode())
        digest.update(b"\0")
        digest.update(str(entry["mode"]).encode())
        digest.update(b"\0")
        digest.update(b"absent" if blob is None else hashlib.sha256(blob).hexdigest().encode())
        digest.update(b"\0")
    digest.update(message)
    return digest.hexdigest()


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
    handoff: Path | None = None,
) -> tuple[Parked | None, str]:
    handoff = Path(handoff) if handoff is not None else handoff_dir(state)
    body_file = handoff / "body.md"
    if not body_file.is_file():
        return None, "no parking request"
    try:
        branch = _git(checkout, "symbolic-ref", "--short", "HEAD")
        head = _git(checkout, "rev-parse", "HEAD")
        parents = _git(checkout, "rev-list", "--parents", "-n", "1", "HEAD").split()[1:]
        dirty = _git(checkout, "status", "--porcelain", "--untracked-files=all")
        before, after = _tree(checkout, base), _tree(checkout, head)
        changed = sorted(path for path in set(before) | set(after) if before.get(path) != after.get(path))
    except (OSError, subprocess.CalledProcessError, ValueError) as error:
        return None, f"cannot read the checkout ({error})"
    recorded = concrete_area(area)
    body = body_file.read_text(errors="replace")
    markers = list(_markers(body)) if body.strip() else []
    if not (branch.startswith("roadmap/") and branch.endswith(f"-{wid}")):
        return None, f"HEAD is on {branch!r}, not this worker's roadmap/<slug>-{wid} branch"
    if parents != [base]:
        return None, "the branch is not exactly one commit on this round's base"
    if dirty:
        return None, "the checkout has uncommitted or untracked changes"
    if not changed or any(not p.startswith(LIBRARY_PREFIX) for p in changed):
        return None, f"the commit must change only {LIBRARY_PREFIX} files"
    if recorded is None:
        return None, "parking needs the concrete roadmap this round pinned or drew"
    if not body.strip():
        return None, "the parking request body is empty"
    if len(markers) != 1:
        return None, f"the PR body needs exactly one tauceti-target marker (found {len(markers)})"
    (focus, ident), _marker = markers[0]
    if concrete_area(focus) is None or not valid_target_slug(ident):
        return None, "the target marker needs a concrete roadmap and a valid target id"
    rc, output = sources_check(checkout, base, runner=runner)
    cited = guard_findings(output, checkout) if rc not in (0, 75) else None
    if rc == 0:
        return None, "the sources guard passes; nothing is blocking this commit"
    if rc == 75:
        return None, "the sources guard could not run (resources or environment); not parking"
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
    entries, blobs = [], []
    try:
        for path in changed:
            old, new = before.get(path), after.get(path)
            if (old and (old[1] != "blob" or old[0] not in _FILE_MODES)) or (
                new and (new[1] != "blob" or new[0] not in _FILE_MODES)
            ):
                return None, "parking stores only regular library files, executables and symlinks"
            blob = None if new is None else _git_bytes(checkout, "cat-file", "blob", new[2])
            entries.append(
                {
                    "path": path,
                    "base": "absent" if old is None else old[2],
                    "base_mode": "absent" if old is None else old[0],
                    "mode": "absent" if new is None else new[0],
                    "post": "absent" if new is None else "blob",
                }
            )
            blobs.append(blob)
        message = _commit_message(checkout, head)
    except (OSError, subprocess.CalledProcessError) as error:
        return None, f"cannot read the captured files ({error})"
    now = time.time() if now is None else now
    record = dict(
        schema=SCHEMA,
        id=ident,
        focus=focus,
        area=recorded,
        repository=repository,
        worker=wid,
        branch=branch,
        base=base,
        head=head,
        changed=changed,
        files=entries,
        blocked_by=dict(phase="sources", cited=sorted(cited), excerpt=output[-2000:]),
        reason=(handoff / "reason.txt").read_text(errors="replace")[:500] if (handoff / "reason.txt").is_file() else "",
        created_at=now,
        checked_at=now,
        launches=0,
        snapshot_sha256=snapshot_digest(entries, blobs, message),
    )
    parked_dir = root(state) / "parked"
    parked_dir.mkdir(parents=True, exist_ok=True)
    final = parked_dir / f"{int(now)}-{uuid.uuid4().hex[:8]}"
    with tempfile.TemporaryDirectory(prefix=".pending-", dir=parked_dir) as tmp:
        staged = Path(tmp) / "record"
        (staged / "files").mkdir(parents=True)
        for index, blob in enumerate(blobs):
            if blob is not None:
                (staged / "files" / f"{index:04d}").write_bytes(blob)
        (staged / "message.txt").write_bytes(message)
        (staged / "body.md").write_text(body)
        atomic_json(staged / "record.json", record)
        os.replace(staged, final)
    shutil.rmtree(handoff, ignore_errors=True)
    return Parked(final, record), f"parked {focus}/{ident} ({head[:12]}), blocked by {', '.join(sorted(cited))}"


def _valid_files(path: Path, record: dict) -> list[bytes | None] | None:
    files = record.get("files")
    paths = record.get("changed")
    listed = (
        [item.get("path") if isinstance(item, dict) else None for item in files] if isinstance(files, list) else None
    )
    if not isinstance(files, list) or not files or not isinstance(paths, list) or paths != listed:
        return None
    blobs = []
    seen = []
    for index, entry in enumerate(files):
        if not isinstance(entry, dict):
            return None
        name, base, mode, post = entry.get("path"), entry.get("base"), entry.get("mode"), entry.get("post")
        base_mode = entry.get("base_mode")
        if not _encodable(name) or not name.startswith(LIBRARY_PREFIX):
            return None
        if base == "absent":
            if base_mode != "absent":
                return None
        elif not (isinstance(base, str) and _OBJECT_ID.fullmatch(base) and base_mode in _FILE_MODES):
            return None
        blob_path = path / "files" / f"{index:04d}"
        if post == "absent" and mode == "absent":
            blobs.append(None)
        elif post == "blob" and mode in _FILE_MODES and blob_path.is_file():
            blobs.append(blob_path.read_bytes())
        else:
            return None
        seen.append(name)
    if seen != sorted(seen) or len(set(seen)) != len(seen):
        return None
    return blobs


def _valid_record(path: Path, record: object) -> bool:
    if not isinstance(record, dict) or record.get("schema") != SCHEMA or _too_deep(record):
        return False
    launches, blocked, digest = record.get("launches"), record.get("blocked_by"), record.get("snapshot_sha256")
    cited = blocked.get("cited") if isinstance(blocked, dict) else None
    if (
        concrete_area(record.get("area")) is None
        or concrete_area(record.get("focus")) is None
        or not valid_target_slug(record.get("id"))
        or any(not isinstance(record.get(key), str) or not record.get(key) for key in _RECORD_STRINGS)
        or not _OBJECT_ID.fullmatch(record["head"])
        or not _OBJECT_ID.fullmatch(record["base"])
        or not valid_resume_branch(record["branch"], record["worker"])
        or not bounded_timestamp(record.get("created_at"))
        or ("checked_at" in record and not bounded_timestamp(record.get("checked_at")))
        or not isinstance(launches, int)
        or isinstance(launches, bool)
        or launches < 0
        or not isinstance(blocked, dict)
        or blocked.get("phase") != "sources"
        or not isinstance(cited, list)
        or not cited
        or any(not isinstance(item, str) or not item.strip() for item in cited)
        or not (path / "message.txt").is_file()
        or not (path / "body.md").is_file()
        or not isinstance(digest, str)
        or not _SHA256.fullmatch(digest)
    ):
        return False
    blobs = _valid_files(path, record)
    if blobs is None or snapshot_digest(record["files"], blobs, (path / "message.txt").read_bytes()) != digest:
        return False
    try:
        body = (path / "body.md").read_text()
    except UnicodeDecodeError:
        return False
    if not body.strip():
        return False
    markers = list(_markers(body))
    return len(markers) == 1 and markers[0][0] == (record["focus"], record["id"])


def quarantine(path: Path, *, log=lambda _m: None) -> Path | None:
    dest_root = path.parent.parent / "quarantine"
    try:
        dest_root.mkdir(parents=True, exist_ok=True)
        target = dest_root / path.name
        if target.exists():
            target = dest_root / f"{path.name}-{uuid.uuid4().hex[:8]}"
        os.replace(path, target)
    except OSError as error:
        log(f"roadmap parking: damaged record {path.name} could not be quarantined ({error})")
        return None
    log(f"roadmap parking: damaged record kept at {target}")
    return target


def _load(path: Path) -> Parked | None:
    try:
        record = json.loads((path / "record.json").read_text())
    except (ValueError, RecursionError, TypeError, UnicodeDecodeError):
        return None
    try:
        if not _valid_record(path, record):
            return None
    except (RecursionError, TypeError, UnicodeEncodeError, ValueError):
        return None
    return Parked(path, record)


def retire(parked: Parked, reason: str) -> Path:
    if not parked.record.get("retired_because"):
        parked.record.update(retired_at=time.time(), retired_because=reason)
        parked.save()
    expired = parked.path.parent.parent / "expired"
    expired.mkdir(parents=True, exist_ok=True)
    target = expired / parked.path.name
    os.replace(parked.path, target)
    parked.path = target
    return target


def parked_present(state: Path, *, log=lambda _m: None) -> bool:
    parked_dir = root(state) / "parked"
    try:
        if not parked_dir.is_dir():
            return False
        return any(_RECORD_DIR.fullmatch(path.name) and path.is_dir() for path in parked_dir.iterdir())
    except OSError as error:
        log(f"roadmap parking: cannot read parked records ({error}); skipping parking")
        return False


def valid_resume_branch(branch: object, worker: object) -> bool:
    if not isinstance(branch, str) or not isinstance(worker, str) or not worker:
        return False
    if not branch.startswith("roadmap/") or not branch.endswith(f"-{worker}") or any(c in branch for c in " \0\n\t"):
        return False
    try:
        branch.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return subprocess.run(["git", "check-ref-format", "--branch", branch], capture_output=True).returncode == 0


def candidates(state: Path, *, now=None, log=lambda _m: None) -> list[Parked]:
    now = time.time() if now is None else now
    found = []
    parked_dir = root(state) / "parked"
    try:
        entries = sorted(parked_dir.iterdir()) if parked_dir.is_dir() else ()
    except OSError as error:
        log(f"roadmap parking: cannot read parked records ({error}); skipping parking")
        return []
    for path in entries:
        if path.name.startswith(".") or not path.is_dir() or not _RECORD_DIR.fullmatch(path.name):
            continue
        try:
            parked = _load(path)
        except OSError as error:
            log(f"roadmap parking: cannot read {path.name} ({error}); retrying later")
            continue
        if parked is None:
            quarantine(path, log=log)
            continue
        if parked.record.get("retired_because"):
            try:
                retire(parked, parked.record["retired_because"])
            except OSError as error:
                log(f"roadmap parking: cannot move retired record {path.name} ({error})")
            continue
        try:
            created = float(parked.record["created_at"])
            checked = float(parked.record["checked_at"]) if "checked_at" in parked.record else 0.0
            launches = int(parked.record["launches"])
        except (TypeError, ValueError, KeyError, OverflowError):
            quarantine(path, log=log)
            continue
        if now - created > MAX_AGE_S or launches >= MAX_LAUNCHES:
            reason = "expired" if now - created > MAX_AGE_S else "exhausted"
            try:
                kept = retire(parked, reason)
            except OSError as error:
                log(
                    f"roadmap parking: {parked.record['focus']}/{parked.record['id']} is {reason} "
                    f"but could not be moved ({error})"
                )
                continue
            log(f"roadmap parking: {parked.record['focus']}/{parked.record['id']} {reason}; kept at {kept}")
            continue
        if now - checked < RECHECK_S:
            continue
        found.append(parked)
    found.sort(
        key=lambda parked: (
            float(parked.record["checked_at"]) if "checked_at" in parked.record else 0.0,
            parked.path.name,
        )
    )
    return found


def resume_branch(checkout: Path, parked: Parked) -> str:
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
    return _run(checkout, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0


def _branch_family(parked: Parked) -> set[str]:
    original = parked.record["branch"]
    suffix = f"-{parked.record.get('worker', '')}"
    stem = original[: -len(suffix)] if suffix != "-" and original.endswith(suffix) else original
    names = {original}
    if parked.record.get("resume_branch"):
        names.add(parked.record["resume_branch"])
    for attempt in range(2, MAX_LAUNCHES + 3):
        names.add(f"{stem}-r{attempt}{suffix if stem != original else ''}")
    return names


def publication_seen(checkout: Path, parked: Parked) -> bool | None:
    """True when a publication ref or remote branch for this record exists. None if the listing failed."""
    names = _branch_family(parked)
    try:
        published = _git_bytes(checkout, "for-each-ref", "--format=%(refname)", "refs/tauceti/published")
        remotes = _git_bytes(checkout, "for-each-ref", "--format=%(refname)", "refs/remotes")
    except (OSError, subprocess.CalledProcessError):
        return None
    for raw in published.splitlines():
        ref = raw.decode("utf-8", "surrogateescape")
        marker = "refs/tauceti/published/scope/"
        if ref.startswith(marker) and "/" in ref[len(marker) :] and ref[len(marker) :].split("/", 1)[1] in names:
            return True
    for raw in remotes.splitlines():
        ref = raw.decode("utf-8", "surrogateescape")
        if ref.startswith("refs/remotes/") and "/" in ref[13:] and ref[13:].split("/", 1)[1] in names:
            return True
    return False


class Unavailable(Exception):
    """Local git trouble unrelated to the record (identity, checkout); retry later, keep the record."""


def head_state(checkout: Path) -> tuple[str | None, str]:
    symbolic = _run(checkout, "symbolic-ref", "-q", "HEAD")
    if symbolic.returncode == 0:
        ref = symbolic.stdout.decode("utf-8", "surrogateescape").strip()
        branch = ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else None
    elif symbolic.returncode == 1:
        branch = None
    else:
        detail = (symbolic.stderr or symbolic.stdout).decode("utf-8", "surrogateescape").strip()
        raise Unavailable(f"cannot read the checkout branch ({detail})")
    try:
        head = _git(checkout, "rev-parse", "HEAD")
    except (OSError, subprocess.CalledProcessError) as error:
        raise Unavailable(f"cannot read HEAD ({error})") from error
    return branch, head


def _entry(checkout: Path, rev: str, path: str) -> tuple[str, str] | None:
    """(mode, blob oid) for `path` at `rev`, or None when the path is absent."""
    result = _run(checkout, "ls-tree", "-z", rev, "--", path)
    if result.returncode:
        raise Unavailable("cannot read the prepared tree")
    raw = result.stdout.split(b"\0", 1)[0]
    if not raw:
        return None
    meta, _name = raw.split(b"\t", 1)
    mode, kind, oid = meta.decode("ascii").split()
    return mode, oid


def _post_oid(checkout: Path, blob: bytes) -> str:
    return _git_bytes(checkout, "hash-object", "--stdin", data=blob).decode().strip()


def apply(checkout: Path, parked: Parked) -> str:
    """Rebuild the captured files on HEAD with plumbing. Returns applied or superseded."""
    if _run(checkout, "var", "GIT_COMMITTER_IDENT").returncode:
        raise Unavailable("git has no committer identity in this checkout")
    try:
        before = _git(checkout, "rev-parse", "HEAD")
        blobs = [
            None if entry["post"] == "absent" else parked.blob(index).read_bytes()
            for index, entry in enumerate(parked.record["files"])
        ]
        if _matches(checkout, before, parked, blobs, authored=True):
            return "integrated"
        if not _matches(checkout, before, parked, blobs, authored=False):
            return "superseded"
        with tempfile.TemporaryDirectory(prefix="park-index-") as tmp:
            env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
            _git(checkout, "read-tree", before, env=env)
            for entry, blob in zip(parked.record["files"], blobs, strict=True):
                if blob is None:
                    _git(checkout, "update-index", "--force-remove", "--", entry["path"], env=env)
                    continue
                oid = _git_bytes(checkout, "hash-object", "-w", "--stdin", data=blob).decode().strip()
                _git(
                    checkout,
                    "update-index",
                    "--add",
                    "--cacheinfo",
                    f"{entry['mode']},{oid},{entry['path']}",
                    env=env,
                )
            tree = _git(checkout, "write-tree", env=env)
        commit = _git(checkout, "commit-tree", tree, "-p", before, "-F", str(parked.message))
        parked.replayed = commit
        _checkout_raw(checkout, commit)
        if not resume_ready(checkout, commit, before):
            raise Unavailable("the rebuilt checkout is not the verified commit")
        if not _replay_matches(checkout, before, parked, blobs):
            return "unexpected"
        return "applied"
    except Unavailable:
        raise
    except (OSError, subprocess.CalledProcessError, KeyError, TypeError) as error:
        raise Unavailable(f"cannot rebuild the parked files ({error})") from error


def _matches(checkout: Path, rev: str, parked: Parked, blobs: list[bytes | None], *, authored: bool) -> bool:
    for entry, blob in zip(parked.record["files"], blobs, strict=True):
        current = _entry(checkout, rev, entry["path"])
        if authored:
            expected = None if blob is None else (entry["mode"], _post_oid(checkout, blob))
        else:
            expected = None if entry["base"] == "absent" else (entry["base_mode"], entry["base"])
        if current != expected:
            return False
    return True


def _checkout_raw(checkout: Path, commit: str, branch: str | None = None) -> None:
    """Point HEAD at `commit` and write index blobs directly, without hooks or filters."""
    if branch is None:
        _git(checkout, "checkout", "-q", "-f", "--detach", commit)
    else:
        _git(checkout, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
    _git(checkout, "read-tree", commit)
    paths = _tree(checkout, commit)
    for path, (mode, kind, oid) in paths.items():
        if kind != "blob":
            continue
        target = checkout / path
        target.parent.mkdir(parents=True, exist_ok=True)
        data = _git_bytes(checkout, "cat-file", "blob", oid)
        if mode == "120000":
            if target.exists() or target.is_symlink():
                target.unlink()
            target.symlink_to(os.fsdecode(data))
        else:
            target.write_bytes(data)
            target.chmod(0o755 if mode == "100755" else 0o644)
    _git(checkout, "checkout-index", "-a", "-f")
    # checkout-index can still smudge; rewrite raw bytes afterwards so the worktree matches the blobs.
    for path, (mode, kind, oid) in paths.items():
        if kind != "blob":
            continue
        target = checkout / path
        data = _git_bytes(checkout, "cat-file", "blob", oid)
        if mode == "120000":
            if not target.is_symlink() or os.fsencode(os.readlink(target)) != data:
                if target.exists() or target.is_symlink():
                    target.unlink()
                target.symlink_to(os.fsdecode(data))
        elif not target.is_file() or target.read_bytes() != data:
            target.write_bytes(data)
            target.chmod(0o755 if mode == "100755" else 0o644)


def resume_ready(checkout: Path, commit: str, base: str) -> bool:
    """HEAD is `commit`, exactly one commit on `base`, and the index and worktree are clean."""
    try:
        head = _git(checkout, "rev-parse", "HEAD")
        parents = _git(checkout, "rev-list", "--parents", "-n", "1", "HEAD").split()[1:]
        dirty = _git(checkout, "status", "--porcelain", "--untracked-files=all")
    except (OSError, subprocess.CalledProcessError) as error:
        raise Unavailable(f"cannot verify the resumed checkout ({error})") from error
    return head == commit and parents == [base] and not dirty


def _replay_matches(checkout: Path, base: str, parked: Parked, blobs: list[bytes | None]) -> bool:
    before, after = _tree(checkout, base), _tree(checkout, "HEAD")
    changed = sorted(path for path in set(before) | set(after) if before.get(path) != after.get(path))
    if changed != list(parked.record["changed"]):
        return False
    for entry, blob in zip(parked.record["files"], blobs, strict=True):
        current = after.get(entry["path"])
        if blob is None:
            if current is not None:
                return False
            continue
        if current is None or current[0] != entry["mode"]:
            return False
        if _git_bytes(checkout, "cat-file", "blob", current[2]) != blob:
            return False
    return True


def restore(checkout: Path, state: tuple[str | None, str]) -> None:
    branch, head = state
    try:
        if branch is None:
            _checkout_raw(checkout, head)
        else:
            _git(checkout, "update-ref", f"refs/heads/{branch}", head)
            _checkout_raw(checkout, head, branch)
        _git(checkout, "clean", "-fdxq", "-e", ".lake")
        dirty = _git(checkout, "status", "--porcelain")
        restored = head_state(checkout)
    except (OSError, subprocess.CalledProcessError, Unavailable) as error:
        raise Unavailable(f"could not restore the prepared checkout after a parked-commit recheck ({error})") from error
    if restored != state or dirty:
        raise Unavailable("could not restore the prepared checkout after a parked-commit recheck")


def start_branch(checkout: Path, parked: Parked) -> str:
    last_error = None
    saved_launches = parked.record.get("launches", 0)
    try:
        head = getattr(parked, "replayed", None) or _git(checkout, "rev-parse", "HEAD")
        if _git(checkout, "rev-parse", "HEAD") != head:
            raise Unavailable("the resumed checkout moved before the branch was created")
        for _ in range(8):
            name = resume_branch(checkout, parked)
            try:
                _git(checkout, "update-ref", f"refs/heads/{name}", head)
                _checkout_raw(checkout, head, name)
            except (OSError, subprocess.CalledProcessError) as error:
                last_error = error
                parked.record["launches"] = int(parked.record.get("launches", 0)) + 1
                continue
            parked.record["launches"] = saved_launches
            parked.record["resume_branch"] = name
            parked.save()
            return name
    finally:
        parked.record["launches"] = saved_launches
    raise Unavailable(f"cannot create a resume branch ({last_error})")


def patch_matches(parked: Parked) -> bool:
    digest = parked.record.get("snapshot_sha256")
    if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
        return False
    blobs = _valid_files(parked.path, parked.record)
    if blobs is None:
        return False
    return snapshot_digest(parked.record["files"], blobs, parked.message.read_bytes()) == digest


def mark_checked(parked: Parked, *, now=None) -> None:
    parked.record["checked_at"] = time.time() if now is None else now
    parked.save()


def _write_record(parked: Parked, updated: dict) -> None:
    try:
        atomic_json(parked.path / "record.json", updated)
    except RecursionError as error:
        raise OSError("cannot serialize parking record") from error
    parked.record = updated


def mark_launch(parked: Parked, *, now=None) -> None:
    updated = dict(parked.record)
    updated.update(launches=int(parked.record.get("launches", 0)) + 1, launched_at=time.time() if now is None else now)
    _write_record(parked, updated)


def refund_launch(parked: Parked) -> None:
    launches = int(parked.record.get("launches", 0))
    if launches > 0:
        updated = dict(parked.record)
        updated["launches"] = launches - 1
        updated.pop("launched_at", None)
        _write_record(parked, updated)


def settle(parked: Parked, published: dict | None, *, log=lambda _m: None) -> None:
    branch = parked.record.get("resume_branch")
    name = f"{parked.record['focus']}/{parked.record['id']}"
    if published and branch in published:
        log(f"roadmap parking: {name} published as {branch}; record kept at {retire(parked, 'published')}")
        return
    if int(parked.record.get("launches", 0)) >= MAX_LAUNCHES:
        log(f"roadmap parking: {name} not published after {MAX_LAUNCHES} tries; kept at {retire(parked, 'exhausted')}")
