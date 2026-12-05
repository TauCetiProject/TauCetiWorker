"""Admin scope grants: paths outside the native path policy in an ordinary batch (decision 344).

Source-candidate CI fails `scope` on a path outside the native path policy unless a repository
admin approved the member that changes it (TauCetiTools `ci_candidate_workflow.member_scope_approval`).
The queue applies the same rule before it inserts, after a repair and before it lands, so the two
cannot disagree in the direction that lets such a path through:

- every first-parent commit of the chain that changes such a path is a single-parent queue squash
  commit whose `Source-PR` and `Accepted-Head` trailers name a member holding a grant;
- the member's grant (its own restricted paths, recorded when an admin approved that exact head)
  includes each of those paths;
- each of those paths has, in the commit, exactly the entry (mode and object, or absence) it has at
  the member's accepted head, so neither a repair nor a replay changes what the admin approved.

`grants` maps `(Source-PR, accepted head)` to the member's granted paths. With no grants this is
the plain native path policy: any restricted change in any commit is refused.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping

from . import chain

# Lake configuration is attested separately before Lake runs and accepts only a narrow class of
# changes, so an admin grant never carries it into an ordinary batch; such a PR lands through
# `bors emergency` (a batch of its own, GitHub CI).
UNGRANTED_PATHS = frozenset({"lakefile.toml", "lakefile.lean"})


def tree_entry(clone: str | os.PathLike[str], commit: str, path: str) -> str | None:
    """`<mode> <type> <object>` of `path` at `commit`, or None when the commit lacks it."""
    out = chain.git(clone, "ls-tree", "-z", "--full-tree", commit, "--", path)
    for record in out.split("\0"):
        meta, _, name = record.partition("\t")
        if name == path:
            return meta
    return None


def violations(
    clone: str | os.PathLike[str],
    base: str,
    tip: str,
    *,
    outside: Callable[[str], bool],
    grants: Mapping[tuple[str, str], frozenset[str]],
) -> list[str]:
    """Why the chain `base..tip` changes restricted paths no grant covers; empty when none."""
    combined = chain.git(clone, "diff", "--name-only", "-z", "--no-renames", base, tip, "--").split("\0")
    if not any(path and outside(path) for path in combined):
        return []
    commits = chain.chain_commits(clone, base, tip)
    single = [commit.sha for commit in commits if len(commit.parents) == 1]
    changed = chain.commit_paths(clone, single)
    problems: list[str] = []
    for commit in commits:
        if len(commit.parents) != 1:
            paths = chain.git(
                clone, "diff", "--name-only", "-z", "--no-renames", commit.parents[0], commit.sha, "--"
            ).split("\0")
            if any(path and outside(path) for path in paths):
                problems.append(f"{commit.sha} changes files outside the native path policy and is not a queue commit")
            continue
        restricted = sorted(path for path in changed[commit.sha] if outside(path))
        if not restricted:
            continue
        source_pr, accepted = commit.source_pr, commit.accepted_head
        granted = grants.get((source_pr, accepted)) if source_pr and accepted else None
        if granted is None:
            problems.append(
                f"{commit.sha} ({source_pr or 'no member'}) changes {', '.join(restricted[:5])} outside the native "
                "path policy without a repository admin's approval of its accepted head"
            )
            continue
        extra = [path for path in restricted if path not in granted]
        if extra:
            problems.append(
                f"{commit.sha} ({source_pr}) changes {', '.join(extra[:5])}, which its approved PR does not"
            )
            continue
        assert accepted is not None
        if not chain.object_exists(clone, accepted):
            problems.append(f"{commit.sha} ({source_pr}): its approved head {accepted} is not available to compare")
            continue
        moved = [
            path for path in restricted if tree_entry(clone, commit.sha, path) != tree_entry(clone, accepted, path)
        ]
        if moved:
            problems.append(
                f"{commit.sha} ({source_pr}) has {', '.join(moved[:5])} other than at its approved head {accepted}"
            )
    return problems


def grantable(paths: list[str]) -> bool:
    """Whether an admin approval may carry these restricted paths into an ordinary batch."""
    return not UNGRANTED_PATHS.intersection(paths)
