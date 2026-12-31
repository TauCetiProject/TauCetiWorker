"""tauceti_worker.umbrellas — named and ad-hoc sets of roadmap areas that `--roadmap-only` can steer toward.

An umbrella NAME is the file `umbrellas/NAME.toml` on the default branch of the roadmap repository
(docs/umbrellas.md). It is read the way config.roadmap_areas reads that repository: from the shared
snapshot, else through the worker's GitHub client, and a read that fails counts as "no umbrella". A
roadmap area of the same name always wins, so a name that is neither an area nor an umbrella keeps
exactly the meaning it had before umbrellas existed.

A comma-separated `--roadmap-only AREA,AREA,...` builds an ad-hoc umbrella with equal weights and no
shared description or section preference, using the same draw, maintenance and backpressure scope.
"""

from __future__ import annotations

import base64
import binascii
import difflib
import re
import subprocess
import tomllib
from dataclasses import dataclass, replace

from .config import Die, log, roadmap_areas, roadmap_only, roadmap_skip
from .constants import ROADMAP, ROADMAP_DIR

UMBRELLA_DIR = "umbrellas"
# A file name, never a path. Anything else is not an umbrella and keeps its old meaning.
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


@dataclass(frozen=True)
class Member:
    """One `[[area]]` of an umbrella file."""

    area: str
    sections: tuple[str, ...] = ()
    weight: int = 1


@dataclass(frozen=True)
class Umbrella:
    name: str
    description: str
    members: tuple[Member, ...]
    ad_hoc: bool = False

    @property
    def label(self) -> str:
        """Short human-readable identifier for logs and runtime status."""
        return "ad-hoc umbrella" if self.ad_hoc else f"umbrella {self.name}"

    def member(self, area: str | None) -> Member | None:
        return next((m for m in self.members if m.area == area), None)


@dataclass(frozen=True)
class UmbrellaRound:
    """An umbrella as one round uses it. `scope` is the member areas whose pull requests the round
    maintains: every member outside --roadmap-skip, merged or not. `current` is the members of `scope`
    that are roadmap areas now, the only ones a round may author in (None until a round that authors
    checks them). `area` is the member drawn for authoring, or None when a target list chooses among
    `current` or the survey is only displayed."""

    umbrella: Umbrella
    scope: frozenset[str]
    area: str | None = None
    current: frozenset[str] | None = None

    def rescoped(self, skip) -> UmbrellaRound:
        """This umbrella under another --roadmap-skip (the dashboard's live dial). `current` can only
        lose members: bringing one back needs a fresh area list."""
        scope = _scope(self.umbrella, skip)
        return replace(self, scope=scope, current=None if self.current is None else self.current & scope)


def _scope(umbrella: Umbrella, skip) -> frozenset[str]:
    skip = set(skip)
    return frozenset(m.area for m in umbrella.members if m.area not in skip)


def is_candidate(name: str | None) -> bool:
    """Whether `name` could name an umbrella at all: not unset, all areas, or a path."""
    return bool(name) and name not in ("any", "auto") and bool(_NAME_RE.fullmatch(name))


def is_area_list(name: str | None) -> bool:
    """Whether `name` uses the comma-separated ad-hoc umbrella syntax."""
    return bool(name and "," in name)


def parse_area_list(name: str) -> tuple[str, ...]:
    """Parse a comma-separated --roadmap-only list into unique area names in order; Die on an empty
    entry, reserved sentinel (`any`/`auto`), or non-name (such as a path)."""
    parts = [part.strip() for part in name.split(",")]
    if any(not part for part in parts):
        raise Die(f"--roadmap-only {name!r} has an empty entry")
    for part in parts:
        if part.lower() in ("any", "auto") or not _NAME_RE.fullmatch(part):
            raise Die(f"--roadmap-only {name!r} contains invalid roadmap area {part!r}")
    return tuple(dict.fromkeys(parts))


def fresh_roadmap_areas(gh) -> list[str] | None:
    """Live directory listing of ROADMAP_DIR from the contents API, or None if unavailable."""
    out = gh.api_jq(f"repos/{ROADMAP}/contents/{ROADMAP_DIR}", '.[] | select(.type=="dir") | .name')
    return None if out is None else out.splitlines()


def parse_umbrella(name: str, data: bytes) -> Umbrella:
    """Parse an umbrella file; Die, naming the file, when it does not parse or lists no area."""
    where = f"umbrella {name} ({UMBRELLA_DIR}/{name}.toml in {ROADMAP})"
    try:
        document = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise Die(f"{where} does not parse: {error}") from None
    description = document.get("description", "")
    if not isinstance(description, str):
        raise Die(f"{where} does not parse: description must be a string")
    tables = document.get("area", [])
    if not isinstance(tables, list) or not all(isinstance(table, dict) for table in tables):
        raise Die(f"{where} does not parse: areas are written as [[area]] tables")
    members: list[Member] = []
    for index, table in enumerate(tables, 1):
        area = table.get("name")
        if not isinstance(area, str) or not _NAME_RE.fullmatch(area):
            raise Die(f"{where} does not parse: [[area]] {index} needs a name, a top-level directory of {ROADMAP_DIR}/")
        if any(member.area == area for member in members):
            raise Die(f"{where} does not parse: {area} is listed twice")
        sections = table.get("sections", [])
        if not isinstance(sections, list) or not all(isinstance(s, str) and s.strip() for s in sections):
            raise Die(f"{where} does not parse: sections of {area} must be a list of non-empty strings")
        weight = table.get("weight", 1)
        if type(weight) is not int or weight < 1:
            raise Die(f"{where} does not parse: weight of {area} must be a positive integer")
        members.append(Member(area, tuple(" ".join(s.split()) for s in sections), weight))
    if not members:
        raise Die(f"{where} lists no area: add an [[area]] table for each roadmap area it covers")
    return Umbrella(name, " ".join(description.split()), tuple(members))


def _umbrella_file(gh, name: str) -> bytes | None:
    """The bytes of umbrellas/NAME.toml, or None when it is absent, unreadable, or NAME is an area."""
    from .shared_repositories import borrowed_snapshot

    try:
        with borrowed_snapshot(ROADMAP, ttl=3600) as tree:
            if tree:
                if (tree / ROADMAP_DIR / name).is_dir():
                    return None  # an area of that name always wins
                path = tree / UMBRELLA_DIR / f"{name}.toml"
                return path.read_bytes() if path.is_file() and not path.is_symlink() else None
    except (OSError, TimeoutError, subprocess.SubprocessError):
        pass
    encoded = gh.api_jq(f"repos/{ROADMAP}/contents/{UMBRELLA_DIR}/{name}.toml", 'select(.type == "file") | .content')
    if not encoded or name in roadmap_areas(gh):
        return None
    try:
        return base64.b64decode(encoded)
    except (binascii.Error, ValueError):
        return None


def read_umbrella(gh, name: str | None) -> Umbrella | None:
    """The umbrella `name` names: an ad-hoc umbrella for a comma-separated area list, else a named
    `umbrellas/NAME.toml` file, or None when it names none."""
    if is_area_list(name):
        return Umbrella(name, "", tuple(Member(area) for area in parse_area_list(name)), ad_hoc=True)
    if not is_candidate(name):
        return None
    data = _umbrella_file(gh, name)
    return None if data is None else parse_umbrella(name, data)


def umbrella_scope(gh, name: str | None, *, display: bool = False) -> UmbrellaRound | None:
    """The umbrella `name` names, scoped by --roadmap-skip, or None. A file that does not parse stops a
    round; a display (`status`, the dashboard) logs it and shows the name as it would show an area."""
    try:
        umbrella = read_umbrella(gh, name)
    except Die as error:
        if not display:
            raise
        log(f"{error}; showing {name} without its umbrella")
        return None
    if umbrella is None:
        return None
    return UmbrellaRound(umbrella, _scope(umbrella, roadmap_skip()))


def umbrella_names(gh) -> list[str] | None:
    """The names of the umbrella files in the roadmap repository, read like roadmap_areas reads the
    areas; None when neither the snapshot nor the API answers (a missing directory is no umbrellas)."""
    from .shared_repositories import borrowed_snapshot

    try:
        with borrowed_snapshot(ROADMAP, ttl=3600) as tree:
            if tree:
                folder = tree / UMBRELLA_DIR
                return sorted(p.stem for p in folder.glob("*.toml") if p.is_file()) if folder.is_dir() else []
    except (OSError, TimeoutError, subprocess.SubprocessError):
        pass
    out = gh.api_jq(
        f"repos/{ROADMAP}/contents/{UMBRELLA_DIR}",
        '.[] | select(.type == "file") | .name | select(endswith(".toml")) | rtrimstr(".toml")',
    )
    return None if out is None else sorted(out.splitlines())


def close_names(name: str, known) -> list[str]:
    """Up to three of `known` an operator may have meant by `name`: a match ignoring case, else the
    nearest spellings."""
    known = sorted(set(known))
    return [k for k in known if k.lower() == name.lower()] or difflib.get_close_matches(name, known, n=3, cutoff=0.7)


def unknown_roadmap(gh, name: str | None) -> str | None:
    """Why `name`, a --roadmap-only value, cannot be used: it names neither a roadmap area, an
    umbrella, nor a valid comma-separated list of roadmap areas. None when it does, when it is unset,
    all areas or auto, or when the lists cannot be read.

    A worker must not run with such a name: the authoring agent tends to guess the roadmap meant and
    label its pull requests with that one, while open-PR backpressure and the scoped survey count
    the name as given and see none of them (TauCetiWorker issue 1164)."""
    if name is None or name in ("", "any", "auto"):
        return None
    if is_area_list(name):
        try:
            requested = parse_area_list(name)
        except Die as error:
            return str(error)
        areas = roadmap_areas(gh)
        if not areas:
            return None
        missing = [area for area in requested if area not in areas]
        if not missing:
            return None
        fresh = fresh_roadmap_areas(gh)
        if fresh is None:
            return None
        areas = sorted(set(areas) | set(fresh))
        missing = [area for area in requested if area not in areas]
        if not missing:
            return None
        names = set(umbrella_names(gh) or ())
        hints = []
        for item in missing:
            if item in names:
                hints.append(f"{item!r} is an umbrella, not a roadmap area")
            elif close := close_names(item, areas):
                hints.append(f"{item!r} (did you mean {' or '.join(close)}?)")
            else:
                hints.append(repr(item))
        return (
            f"--roadmap-only {name!r} has invalid roadmap area(s): {', '.join(hints)}; see the directories of {ROADMAP}"
        )
    areas = roadmap_areas(gh)
    if not areas or name in areas:
        return None
    names = umbrella_names(gh)
    if names is None or name in names:
        return None
    # The lists above may come from a snapshot up to an hour old: confirm a miss against the API, so
    # an area or umbrella merged since is not refused. A miss that cannot be confirmed is let through;
    # every round checks again.
    fresh = fresh_roadmap_areas(gh)
    if fresh is None or name in fresh:
        return None
    if is_candidate(name) and gh.api_jq(f"repos/{ROADMAP}/contents/{UMBRELLA_DIR}/{name}.toml", ".type") == "file":
        return None
    areas = sorted(set(areas) | set(fresh))
    close = close_names(name, [*areas, *names])
    hint = f"did you mean {' or '.join(close)}?" if close else f"see the directories of {ROADMAP} and its umbrellas/"
    return f"--roadmap-only {name!r} names no roadmap area or umbrella in {ROADMAP}; {hint}"


def unknown_skips(gh, skip) -> str | None:
    """A warning naming the --roadmap-skip entries that are not roadmap areas, or None when every
    entry is one or the area list cannot be read. A stale entry is harmless, so this only warns."""
    if not skip:
        return None
    areas = roadmap_areas(gh)
    missing = [area for area in skip if areas and area not in areas]
    if not missing:
        return None
    parts = []
    for area in missing:
        close = close_names(area, areas)
        parts.append(f"{area} (did you mean {' or '.join(close)}?)" if close else area)
    return f"--roadmap-skip names no roadmap area: {', '.join(parts)}; those entries skip nothing"


def display_umbrella(gh) -> UmbrellaRound | None:
    """The umbrella a status or dashboard survey shows for the current --roadmap-only, if any."""
    return umbrella_scope(gh, roadmap_only(), display=True)


def umbrella_prompt(scope: UmbrellaRound | None, area: str, *, assigned: bool = False) -> str:
    """The roadmap prompt's umbrella sentences, or "" outside a named umbrella round. They follow the
    sentence naming the assigned roadmap; the section preference applies only to a drawn area, not to
    an item a target list assigned."""
    if scope is None or scope.umbrella.ad_hoc:
        return ""
    umbrella = scope.umbrella
    text = (
        f" It is a member of the umbrella `{umbrella.name}`"
        if assigned
        else f" It was drawn from the umbrella `{umbrella.name}`"
    )
    if umbrella.description:
        text += f": {umbrella.description}" + ("" if umbrella.description.endswith((".", "!", "?")) else ".")
    else:
        text += "."
    member = None if assigned else umbrella.member(area)
    if member is not None and member.sections:
        text += (
            f" Within `{area}`, prefer the targets of {', '.join(member.sections)}, which the umbrella's goal "
            f"cites; if all of them are done or claimed, any other target of `{area}` is acceptable."
        )
    return text
