"""Lazy-artifact build for `tauceti verify`: fetch only the cache map, build what the change can affect.

Lake compiles a module only when its inputs differ from the published ones, so after an eager fetch
the whole-library `lake build --iofail` compiles the changed modules and their transitive importers
and restores the rest. This module names that set from the import graph of the full source tree, so
`verify` can fetch just the revision's mapping (`lake cache get --mappings-only`) and let Lake
download the artifacts of the set's import closure on demand.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .constants import LEAN_ROOT, TAUCETI
from .verification_scope import MODULE, git

LEAN_DIR = LEAN_ROOT.replace(".", "/")
# The same variable agents.TAUCETI_CACHE_SERVICE reads: Lake's name for the public TauCeti cache.
SERVICE = os.environ.get("TAUCETI_CACHE_SERVICE", "tauceti-public")
# Set by the worker once it has installed this round's TauCeti outputs from the host's shared store.
SHARED_INSTALLED = "TAUCETI_PR_CACHE_INSTALLED"
# Total bytes of module arguments one `lake build` command may carry; a larger set builds everything.
ARGV_LIMIT = 200_000
IDLE_DEFAULT_S = 1800.0
TRANSFER_PAUSE_S = 2.0  # between attempts at a map fetch that failed in transit, as lake-cache-get.sh
HEADER_READS = (8 << 10, 128 << 10, 4 << 20)
TRUTHY = {"1", "true", "yes", "on"}

# Lake's wording, as scripts/lake-cache-get.sh in TauCetiTools reads it.
MISS = re.compile(r"no outputs found|outputs not found for revision")
SERVICE_MISSING = re.compile(r"service `[^`]*` not found")
FORBIDDEN = re.compile(r"status code: 403|error 403")
CHALLENGE_PAGE = "<title>Just a moment...</title>"
CACHE_REVISION = re.compile(r"downloading build outputs for revision ([0-9a-f]{40})")
JOB = re.compile(r"^\s*\S+\s+\[\d+/\d+\]\s+(Built|Fetched|Replayed)\s+([A-Za-z_][\w'.]*)(?:\s|$)", re.M)
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


class Unplannable(Exception):
    """The import graph cannot be trusted, so the caller builds the whole library."""


class _More(Exception):
    """The header runs past the bytes read so far."""


def requested(flag: bool = False, environ=None) -> bool:
    environ = os.environ if environ is None else environ
    return bool(flag) or environ.get("TAUCETI_VERIFY_LAZY_BUILD", "").strip().lower() in TRUTHY


def max_revs(environ=None) -> str:
    value = (os.environ if environ is None else environ).get("LAKE_CACHE_MAX_REVS", "100")
    if not re.fullmatch(r"[0-9]+", value):
        raise ValueError("LAKE_CACHE_MAX_REVS must be a natural number")
    return value


def idle_limit(environ=None) -> float | None:
    """Seconds of silent build log after which a lazy build is called stalled (None for never)."""
    raw = (os.environ if environ is None else environ).get("TAUCETI_VERIFY_LAZY_IDLE_S")
    try:
        value = IDLE_DEFAULT_S if raw in (None, "") else float(raw)
    except ValueError:
        value = IDLE_DEFAULT_S
    return value if value > 0 else None


def challenge_backoff(environ=None) -> list[float]:
    """Waits after a Cloudflare challenge, in seconds: the variable lake-cache-get.sh reads."""
    raw = (os.environ if environ is None else environ).get("LAKE_CACHE_CHALLENGE_BACKOFF", "60 120 240")
    try:
        return [float(word) for word in raw.split()]
    except ValueError:
        return [60.0, 120.0, 240.0]


def fetch_argv(revs: str) -> list[str]:
    return ["lake", "cache", "get", "--service", SERVICE, "--repo", TAUCETI, "--mappings-only", f"--max-revs={revs}"]


def build_argv(targets) -> list[str]:
    return ["lake", "build", "--iofail", *(f"+{module}" for module in targets)]


def classify_fetch(text: str) -> str:
    """`miss`, `service`, `challenge` or `transfer`: why a `lake cache get --mappings-only` failed."""
    if MISS.search(text):
        return "miss"
    if SERVICE_MISSING.search(text):
        return "service"
    if FORBIDDEN.search(text) and CHALLENGE_PAGE in text:
        return "challenge"
    return "transfer"


def cache_revision(text: str) -> str | None:
    """The revision whose map Lake settled on: the last one it announced downloading."""
    found = CACHE_REVISION.findall(text)
    return found[-1] if found else None


def build_jobs(text: str, targets=None) -> dict:
    """Which modules a lazy build compiled and which Lake fetched, from its log.

    A failed or challenged artifact download is not an error to Lake: it compiles the module instead
    and `--iofail` stays quiet, so a module outside `targets` that was built (not fetched) is the
    only trace of it. The same appears when the published revision predates the merge base.
    """
    jobs = JOB.findall(ANSI.sub("", text))
    built = sorted({name for kind, name in jobs if kind == "Built"})
    fetched = sorted({name for kind, name in jobs if kind == "Fetched"})
    counts = dict(built=len(built), fetched=len(fetched))
    if targets is None:  # the whole library: every module is in the set
        return counts
    outside = sorted(set(built) - set(targets))
    return dict(counts, built_outside=outside[:50], built_outside_count=len(outside))


def _skip(text: str, pos: int, final: bool) -> int:
    """Past whitespace and comments (line, block, nested, doc) from `pos`."""
    n = len(text)
    while pos < n:
        if text[pos].isspace() or text[pos] == "﻿":
            pos += 1
        elif text.startswith("--", pos):
            end = text.find("\n", pos)
            if end < 0:
                if not final:
                    raise _More
                return n
            pos = end + 1
        elif text.startswith("/-", pos):
            depth, pos = 1, pos + 2
            while depth:
                opening, closing = text.find("/-", pos), text.find("-/", pos)
                if closing < 0:
                    if not final:
                        raise _More
                    return n
                if 0 <= opening < closing:
                    depth, pos = depth + 1, opening + 2
                else:
                    depth, pos = depth - 1, closing + 2
        else:
            break
    return pos


def parse_header(text: str, final: bool = True) -> list[str]:
    """The modules the file imports, from its header only (`module`, `prelude`, then `import` lines).

    Raises `_More` when the header may continue past `text` and `final` is false, and `Unplannable`
    for a module name the graph cannot read (guillemets).
    """
    n = len(text)
    pos = 0

    def token():
        nonlocal pos
        pos = _skip(text, pos, final)
        if pos >= n:
            if not final:
                raise _More
            return None
        end = pos
        while end < n and not text[end].isspace():
            end += 1
        word = text[pos:end]
        cut = min((i for i in (word.find("--"), word.find("/-")) if i >= 0), default=-1)
        if cut >= 0:
            word, end = word[:cut], pos + cut
        elif end >= n and not final:
            raise _More
        pos = end
        return word

    imports: list[str] = []
    word = token()
    while word in ("module", "prelude"):
        word = token()
    while True:
        while word in ("public", "meta"):
            word = token()
        if word != "import":
            return imports
        word = token()
        if word == "all":
            word = token()
        if not word or "«" in word or "»" in word:
            raise Unplannable("an import the header parser cannot read")
        imports.append(word)
        word = token()


def header_imports(path: Path) -> list[str]:
    size = path.stat().st_size
    for limit in (*HEADER_READS, size):
        with path.open("rb") as source:
            data = source.read(limit)
        final = len(data) >= size or len(data) < limit
        try:
            return parse_header(data.decode("utf-8", errors="replace"), final)
        except _More:
            continue
    raise Unplannable(f"header of {path.name} not terminated")


def module_files(root: Path) -> dict[str, Path]:
    """Every library module present in the working tree, as Lake's `TauCeti.*` glob finds them."""
    found: dict[str, Path] = {}
    top = root / (LEAN_DIR + ".lean")
    if top.is_file():
        found[LEAN_ROOT] = top
    base = root / LEAN_DIR
    for directory, dirs, files in os.walk(base, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in {".git", ".lake"})
        for name in sorted(files):
            if not name.endswith(".lean"):
                continue
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            if not MODULE.fullmatch(relative):
                raise Unplannable(f"source outside the module inventory: {relative}")
            found[relative[:-5].replace("/", ".")] = path
    return found


def import_graph(root: Path, *, deleted=()) -> dict[str, list[str]]:
    """Module to the library modules it imports, from the full source tree's headers."""
    files = module_files(root)
    tracked = {
        entry.decode(errors="surrogateescape")
        for entry in git(root, "ls-files", "-z", "--", LEAN_DIR, LEAN_DIR + ".lean").split(b"\0")
        if entry.endswith(b".lean")
    }
    # Exempt a missing tracked source only when it is both a genuine working-tree deletion
    # (excluding --skip-worktree) and represented in the deletion seeds (excluding --assume-unchanged).
    exempt: set[str] = set()
    if deleted:
        seeded = set(deleted)
        exempt = {
            name
            for entry in git(root, "ls-files", "--deleted", "-z", "--", LEAN_DIR, LEAN_DIR + ".lean").split(b"\0")
            if entry.endswith(b".lean")
            and (name := entry.decode(errors="surrogateescape"))[:-5].replace("/", ".") in seeded
        }
    absent = sorted(name for name in tracked - exempt if name[:-5].replace("/", ".") not in files)
    if absent:
        raise Unplannable(f"tracked sources missing from the checkout (sparse or partial): {absent[0]}")
    prefix = LEAN_ROOT + "."
    # The root is a node too: a module may import it, and the root may re-export a changed module.
    return {
        module: sorted({name for name in header_imports(path) if name == LEAN_ROOT or name.startswith(prefix)})
        for module, path in files.items()
    }


@dataclass
class Plan:
    mode: str  # "lazy": build `targets`; "full": the whole-library build
    reason: str
    changed: list[str] = field(default_factory=list)
    targets: list[str] = field(default_factory=list)
    fetch: bool = True  # whether the build needs the cache map fetched first
    extra: int = 0  # targets that are neither changed nor importers: modules named for lint only
    deleted: list[str] = field(default_factory=list)

    def summary(self) -> dict:
        return dict(
            mode=self.mode,
            reason=self.reason,
            changed=len(self.changed),
            deleted=len(self.deleted),
            importers=max(len(self.targets) - len(self.changed) - self.extra, 0),
            lint_modules=self.extra,
            targets=len(self.targets),
        )


def plan(root: Path, scope: dict, *, extra=(), environ=None) -> Plan:
    """The modules to build: the changed ones and everything that transitively imports them or a deleted module.

    `extra` names unchanged modules the lint phase will import (`--lint-modules`); they are built too,
    which fetches them, but their importers are not.
    """
    environ = os.environ if environ is None else environ
    if environ.get(SHARED_INSTALLED) == "1":
        return Plan("full", "this round's TauCeti outputs are installed from the host's shared store", fetch=False)
    if scope["mode"] == "scoped":
        deleted: list[str] = []
    elif scope["mode"] == "full" and scope.get("broad_reasons") == [] and scope.get("deleted_modules"):
        deleted = sorted(scope["deleted_modules"])
    else:
        return Plan("full", f"{scope['mode']} scope: {scope['reason']}")
    changed = sorted(scope["modules"])
    try:
        graph = import_graph(root, deleted=deleted)
        missing = [module for module in changed if module not in graph]
        if missing:
            raise Unplannable(f"changed module not in the source tree: {missing[0]}")
        present = [module for module in deleted if module in graph]
        if present:
            raise Unplannable(f"deleted module still in the source tree: {present[0]}")
    except (Unplannable, OSError) as error:
        return Plan("full", f"import graph unavailable: {error}", changed, deleted=deleted)
    importers: dict[str, list[str]] = {}
    for module, imports in graph.items():
        for name in imports:
            importers.setdefault(name, []).append(module)
    seen = set(changed)
    queue = list(changed) + list(deleted)
    while queue:
        for module in importers.get(queue.pop(), ()):
            if module not in seen:
                seen.add(module)
                queue.append(module)
    added = sorted({module for module in extra if module in graph} - seen)
    targets = sorted(seen | set(added))
    size = sum(len(module) + 2 for module in targets)
    if size > ARGV_LIMIT:
        return Plan(
            "full", f"{len(targets)} modules to build exceed the argument limit", changed, targets, deleted=deleted
        )
    reason = f"against {scope['merge_base']}" + (f" ({len(deleted)} deleted)" if deleted else "")
    return Plan("lazy", reason, changed, targets, fetch=bool(targets), extra=len(added), deleted=deleted)
