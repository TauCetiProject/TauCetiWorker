"""Shared repair machinery of the AI merge queue: preparation, prompt, agent run, chain checks.

Both the historical repair experiments (``repair_experiment.py``, increment 0) and the worker-side
repair task (``repair_task.py``, increment 1) hand an agent a failed attributed chain with warm build
artifacts and measure what comes back. The pieces they share live here:

- chain reading and per-PR comparison (``read_chain``, ``validate_chain``, ``compare_chains``,
  ``owners_of``), a thin layer over ``tauceti_queue.chain`` that also understands Bors's retained
  squash chains, whose PR identity is in the subject rather than a trailer;
- private worktrees and the private artifact pool (``checkout_worktree``, ``lake_env``,
  ``prune_pool``), and warm artifact preparation (``prepare_artifacts``): the published ``main``
  cache at the batch's base plus an incremental build of the batch's own modules, which the plan
  names as the default artifact source;
- the agent prompt (``compose_prompt``): the plan's instruction verbatim, then what happened in plain
  words, the evidence with the git refs the agent needs (owning commits, the conflicting commit, the
  clean prefix, base and target), the result the queue expects, the editing instruction and the
  local verification; the member listings go to ``.tauceti-repair/members.jsonl`` in the worktree
  with the agent's one check command, ``.tauceti-repair/check``, and its scoped build,
  ``.tauceti-repair/build`` (``repair_tools``), beside them (``write_listings``);
- the agent run through the worker's host agent path (``agent_environment``, ``run_agent``) and
  the usage accounting from its stream-json transcript (``agent_usage``);
- the result checks (``chain_report``): ``chain.validate`` for membership, history and trailers,
  ``chain.compare`` for append-only messages and provenance, and the list of members whose content
  changed without an appended explanation.

Nothing here publishes anything. Only ``prepare_artifacts`` (the Lake cache service) and the agent
itself touch the network.
"""

from __future__ import annotations

import collections
import dataclasses
import datetime as dt
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from tauceti_queue import chain as chain_tool
from tauceti_queue import diagnostics, diff_guard, repair_agent_tools, repair_sandbox, repair_tools
from tauceti_queue.mixed_identity import public

DEFAULT_REPOSITORY = "TauCetiProject/TauCeti"
CACHE_DOMAIN = os.environ.get("TAUCETI_CACHE_DOMAIN", "cache.taucetiproject.org")
CACHE_SERVICE = os.environ.get("TAUCETI_CACHE_SERVICE", "tauceti-public")

# The plan's agent instruction, used verbatim ("Explanations and PR comments").
AGENT_INSTRUCTION = (
    "Resolve the reported conflicts or CI failures in this batch. Preserve the constituent PRs' intent as "
    "best you can; where they conflict, use your judgment to choose the best alternative or combination. "
    "Update the constituent commits: each squash commit keeps its `Source-PR:` and `Accepted-Head:` trailers "
    "and its subject ending in ` (#N)`, one commit per PR, in the same order. When you change a commit's "
    "content, append a very concise explanation of what changed and why to its existing message. If a "
    "contribution cannot be made to pass, reduce it to the part that does, down to an empty commit, and "
    "say so in its message."
)
# The instruction of a rebase task, which resolves one conflicting commit in the working tree.
RESOLUTION_INSTRUCTION = (
    "Resolve the conflict in the one commit described below. Preserve its pull request's intent and what the "
    "target changed; where they conflict, use your judgment to choose the best alternative or combination. "
    "Edit only the files in the working tree and write your explanation as described below: the worker makes "
    "the commit, with the commit's own message and trailers. If the contribution cannot be made to apply, "
    "reduce it to the part that does, down to nothing, and say so in your explanation."
)

SUBJECT_PR = re.compile(r"\(#(\d+)\)\s*$")
MODULE_PATH = re.compile(r"TauCeti(?:/[A-Za-z_][A-Za-z0-9_']*)+\.lean")
PRIVATE_DECL = re.compile(r"^_private\.((?:[A-Za-z_][A-Za-z0-9_']*\.)*[A-Za-z_][A-Za-z0-9_']*)\.\d+\.")
TRAILER_LINE = re.compile(r"^(Source-PR|Accepted-Head):\s*(.+?)\s*$")
FAILED_MODULE = re.compile(r"^✖ \[\d+/\d+\] (?:Building|Running) (TauCeti(?:\.[A-Za-z_][A-Za-z0-9_']*)+)")
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
STAMP = re.compile(r"^\d{4}-\d\d-\d\dT[0-9:.]+Z ")


# ----------------------------------------------------------------------------------------------
# Diagnostics (pure)


def declaration_module(declaration: str) -> str | None:
    """``_private.TauCeti.A.B.0.TauCeti.c`` names its defining module ``TauCeti/A/B.lean``.

    A plain declaration name has no module information; the environment lint driver now emits the
    module path explicitly (staging-triage.md change 4) and older journals only have the private form.
    """
    match = PRIVATE_DECL.match(declaration)
    if not match:
        return None
    parts = match.group(1).split(".")
    if parts[0] != "TauCeti" or len(parts) < 2:
        return None
    return "/".join(parts) + ".lean"


def module_to_path(module: str) -> str:
    return module.replace(".", "/") + ".lean"


# Task kinds whose agent finishes a replay of the chain onto ``onto``: the head's rebase onto `main`, and
# the next open batch's pre-rebase onto the head's tip (the next head's expected base).
REBASE_KINDS = ("rebase_conflict", "pre_rebase")


def empty_findings() -> dict:
    """The diagnostics structure the prompt consumes; every producer fills a copy of this."""
    return {
        "compiler_errors": [],
        "duplicate_declarations": [],
        "import_collisions": [],
        "lint": {"findings": [], "report": []},
        "failed_modules": [],
        "built_modules": 0,
        "canceled_jobs": 0,
    }


def normalise_findings(raw: dict | None) -> dict:
    """A findings dict with every key present, from a possibly partial one (a service's diagnostics)."""
    findings = empty_findings()
    if not raw:
        return findings
    for key in ("compiler_errors", "duplicate_declarations", "import_collisions", "failed_modules"):
        value = raw.get(key)
        if isinstance(value, list):
            findings[key] = list(value)
    lint = raw.get("lint")
    if isinstance(lint, dict):
        findings["lint"] = {"findings": list(lint.get("findings") or []), "report": list(lint.get("report") or [])}
    for key in ("admission_predictions",):
        if isinstance(raw.get(key), dict):
            findings[key] = raw[key]
    for key in ("built_modules", "canceled_jobs"):
        value = raw.get(key)
        if isinstance(value, int):
            findings[key] = value
    return findings


DIAGNOSTIC_KINDS = {
    "compiler": "compiler",
    "compiler_error": "compiler",
    "error": "compiler",
    "audit": "audit",
    "duplicate_declaration": "audit",
    "import_collision": "audit",
    "lint": "lint",
    "environment_linter": "lint",
}
LOCATION = re.compile(r"^(?P<path>\S+?\.lean):(?P<line>\d+):(?P<column>\d+):?\s*(?P<rest>.*)$", re.S)
# Lake's errors for a module it could not read, which name no line (``diagnostics.parse_log``).
UNLOCATED_REASONS = ("bad_import", "missing_source")
# Staging's import-header preflight, on the importer: ``missing project import TauCeti.B: expected
# TauCeti/B.lean in ...``.
MISSING_IMPORT = re.compile(r"missing project import \S+: expected (TauCeti/\S+\.lean)")


def findings_from_diagnostics(entries: list | dict | None) -> dict:
    """The findings structure from the controller's task diagnostics.

    The controller hands the repair task a list of findings, each ``{kind, module, message}`` as the
    CI adapter extracted them, and for a rebase conflict one ``{kind: "conflict", source_pr, commit, paths,
    onto, pending, clean_prefix_tip, landed_on_base}`` entry (``commit`` is the conflicting commit the
    task resolves onto ``clean_prefix_tip``; ``landed_on_base`` lists the members the
    target already carries, ``{source_pr, commit}`` each). Compiler findings become ``compiler_errors`` (with the
    line and column parsed from the message when it starts with ``path:line:col``), lint findings keep
    their module and message, every other kind is kept under ``other``, the conflict entry under
    ``conflict``, and a pre-rebase's ``{kind: "cross_batch", removed_used, added_by_both}`` entry (the
    predicted ripples from the head, ``repair_context.cross_batch``) under ``cross_batch``, and its
    ``{kind: "prepare_errors", task_id, errors}`` entry (the errors the batch's preparation left) under
    ``prepare_errors``. A dict is taken as an already structured findings record.
    """
    if isinstance(entries, dict):
        findings = normalise_findings(entries)
        findings.setdefault("other", [])
        findings.setdefault("conflict", entries.get("conflict") if isinstance(entries.get("conflict"), dict) else None)
        return findings
    findings = empty_findings()
    findings["other"] = []
    findings["conflict"] = None
    for raw in entries or []:
        if not isinstance(raw, dict):
            continue
        kind = str(raw.get("kind") or "")
        if kind == "admission_predictions":
            findings["admission_predictions"] = raw
            continue
        if kind == "cross_batch":
            findings["cross_batch"] = raw
            continue
        if kind == "prepare_errors":
            findings["prepare_errors"] = raw
            continue
        if kind == "parallel_check":
            findings["parallel_check"] = raw  # the head's parallel local check: no finding of its own
            continue
        if kind == "pre_rebased_chain":
            continue  # the worker's input (`repair_task.seed_pre_rebased`), not a finding
        module = str(raw.get("module") or raw.get("path") or "")
        message = str(raw.get("message") or "")
        if kind == "conflict":
            findings["conflict"] = {
                "member": raw.get("source_pr") or raw.get("member"),
                "commit": raw.get("commit"),
                "paths": list(raw.get("paths") or []),
                "onto": raw.get("onto"),
                "pending": list(raw.get("pending") or []),
                "clean_prefix_tip": raw.get("clean_prefix_tip"),
                "landed_on_base": [
                    entry
                    for entry in raw.get("landed_on_base") or []
                    if isinstance(entry, dict) and entry.get("source_pr")
                ],
                "message": message,
            }
            continue
        family = DIAGNOSTIC_KINDS.get(kind)
        if family == "compiler":
            # ``diagnostics.parse_log`` names the module (``TauCeti.A.B``) and the file (``path``): the
            # prompt names the file, which is what ownership and the agent's edits are keyed on.
            path = str(raw.get("path") or "")
            path = path if path.endswith(".lean") else module
            line = raw.get("line", raw.get("line_number", 0))
            entry = {"path": path, "line": line, "column": raw.get("column", 0), "message": message}
            located = LOCATION.match(message.removeprefix("error: "))
            if located and (not path or located.group("path").endswith(path) or path.endswith(located.group("path"))):
                entry.update(
                    path=path or located.group("path"),
                    line=int(located.group("line")),
                    column=int(located.group("column")),
                    message=re.sub(r"^error:\s*", "", located.group("rest").strip()),
                )
            if raw.get("reason") in UNLOCATED_REASONS:
                entry["reason"] = raw["reason"]
            if entry not in findings["compiler_errors"]:
                findings["compiler_errors"].append(entry)
            if module and module not in findings["failed_modules"]:
                findings["failed_modules"].append(module)
        elif family == "lint":
            entry = {
                "linter": raw.get("linter") or kind,
                "declaration": raw.get("declaration") or message,
                "path": module,
            }
            if raw.get("path"):
                entry["path"] = str(raw["path"])
            if entry not in findings["lint"]["findings"]:
                findings["lint"]["findings"].append(entry)
        elif family == "audit" and (duplicate := diagnostics.DUPLICATE.fullmatch(message.strip())):
            # CI's (and the worker's) audit names both owners on one line; one entry naming both modules.
            declaration, modules = duplicate.group(1), [duplicate.group(2), duplicate.group(3)]
            entry = {"declaration": declaration, "modules": [m for m in modules if m.startswith("TauCeti.")]}
            if entry["modules"] and entry not in findings["duplicate_declarations"]:
                findings["duplicate_declarations"].append(entry)
        elif family == "audit" and (collision := diagnostics.AUDIT.fullmatch(message.strip())):
            entry = {
                "module": collision.group(1),
                "declaration": collision.group(2),
                "other_module": collision.group(3),
            }
            if entry not in findings["import_collisions"]:
                findings["import_collisions"].append(entry)
        else:
            findings["other"].append({"kind": kind or "finding", "module": module, "message": message})
    return findings


def findings_modules(findings: dict) -> list[str]:
    modules: dict[str, None] = {}
    for error in findings["compiler_errors"]:
        modules.setdefault(error["path"], None)
    for duplicate in findings["duplicate_declarations"]:
        for module in duplicate["modules"]:
            modules.setdefault(module_to_path(module), None)
    for collision in findings["import_collisions"]:
        modules.setdefault(module_to_path(collision["module"]), None)
        modules.setdefault(module_to_path(collision["other_module"]), None)
    for finding in findings["lint"]["findings"]:
        path = finding.get("path") or (
            declaration_module(finding["declaration"]) if finding.get("declaration") else None
        )
        if path:
            modules.setdefault(path, None)
    return list(modules)


def findings_kinds(findings: dict | None) -> list[str]:
    if not findings:
        return []
    kinds = []
    if findings.get("compiler_errors"):
        kinds.append("compiler")
    if findings.get("duplicate_declarations") or findings.get("import_collisions"):
        kinds.append("audit")
    if (findings.get("lint") or {}).get("findings"):
        kinds.append("lint")
    return kinds


# ----------------------------------------------------------------------------------------------
# Git helpers and chains


def git(
    clone: Path,
    *args: str,
    check: bool = True,
    env: dict | None = None,
    input: str | None = None,
    deadline: float | None = None,
) -> str:
    """Run git in ``clone``. Past ``deadline`` (``time.monotonic()``) it is killed, with TimeoutExpired."""
    result = subprocess.run(
        ["git", "-C", str(clone), *args],
        text=True,
        capture_output=True,
        env=env,
        input=input,
        check=False,
        timeout=None if deadline is None else deadline - time.monotonic(),
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed ({result.returncode}): {result.stderr.strip()}")
    return result.stdout


@dataclasses.dataclass
class ChainCommit:
    sha: str
    parent: str
    tree: str
    parent_tree: str
    pr: int | None
    accepted_head: str | None
    subject: str
    message: str  # full message without the Source-PR/Accepted-Head trailers

    @property
    def empty(self) -> bool:
        return self.tree == self.parent_tree


def _commit_fields(clone: Path, sha: str) -> tuple[str, str, str, str]:
    """(parent, tree, subject, body) for a commit; requires exactly one parent."""
    out = git(clone, "show", "-s", "--format=%P%x00%T%x00%s%x00%B", sha)
    parents, tree, subject, body = out.split("\x00", 3)
    parent_list = parents.split()
    if len(parent_list) != 1:
        raise RuntimeError(f"commit {sha[:12]} has {len(parent_list)} parents; the chain must be single-parent")
    return parent_list[0], tree, subject, body


def split_trailers(message: str) -> tuple[str, dict[str, str]]:
    """The message without its identity trailers, and the trailers.

    The trailers are looked for on any line, not only in the final paragraph: an agent that appends
    its explanation after the existing message leaves them mid-message, where git's own
    `interpret-trailers` no longer recognises them (observed in candidate 1931's repair).
    """
    trailers: dict[str, str] = {}
    kept: list[str] = []
    for line in message.split("\n"):
        match = TRAILER_LINE.match(line)
        if match:
            trailers.setdefault(match.group(1), match.group(2))
            continue
        kept.append(line)
    body = "\n".join(kept)
    body = re.sub(r"\n{3,}", "\n\n", body).rstrip("\n") + "\n"
    return body, trailers


def read_chain(clone: Path, base: str, tip: str) -> list[ChainCommit]:
    """The linear chain base..tip, oldest first, with each commit's PR identity.

    The PR comes from the ``Source-PR`` trailer when present (an attributed chain) and from Bors's
    ``(#N)`` subject suffix otherwise (the retained squash chain).
    """
    shas = git(clone, "rev-list", "--reverse", "--first-parent", f"{base}..{tip}").split()
    chain: list[ChainCommit] = []
    expected_parent = git(clone, "rev-parse", f"{base}^{{commit}}").strip()
    parent_tree = git(clone, "rev-parse", f"{base}^{{tree}}").strip()
    for sha in shas:
        parent, tree, subject, body = _commit_fields(clone, sha)
        if parent != expected_parent:
            raise RuntimeError(f"commit {sha[:12]} does not continue the chain (parent {parent[:12]})")
        message, trailers = split_trailers(body)
        pr = None
        if "Source-PR" in trailers:
            try:
                pr = pr_number(trailers["Source-PR"])
            except (ValueError, IndexError):
                pr = None
        if pr is None:
            match = SUBJECT_PR.search(subject)
            pr = int(match.group(1)) if match else None
        chain.append(ChainCommit(sha, parent, tree, parent_tree, pr, trailers.get("Accepted-Head"), subject, message))
        expected_parent, parent_tree = sha, tree
    return chain


def validate_chain(
    clone: Path, base: str, tip: str, member_prs: list[int], chain: list[ChainCommit] | None = None
) -> list[str]:
    """Single-parent history on the declared base, one Source-PR per commit, bijection with members."""
    problems: list[str] = []
    try:
        chain = chain if chain is not None else read_chain(clone, base, tip)
    except RuntimeError as error:
        return [str(error)]
    if subprocess.run(["git", "-C", str(clone), "merge-base", "--is-ancestor", base, tip], check=False).returncode != 0:
        problems.append("base is not an ancestor of the tip")
    prs = [c.pr for c in chain]
    if any(p is None for p in prs):
        problems.append("a commit has no Source-PR identity")
    if any(c.accepted_head is None for c in chain):
        problems.append("a commit has no Accepted-Head trailer")
    counts = collections.Counter(p for p in prs if p is not None)
    duplicates = sorted(p for p, n in counts.items() if n > 1)
    if duplicates:
        problems.append(f"PRs with more than one commit: {duplicates}")
    missing = sorted(set(member_prs) - set(counts))
    if missing:
        problems.append(f"members without a commit: {missing}")
    extra = sorted(set(counts) - set(member_prs))
    if extra:
        problems.append(f"commits for non-members: {extra}")
    return problems


def _patch_id(clone: Path, commit: ChainCommit) -> str:
    if commit.empty:
        return "empty"
    patch = git(clone, "diff-tree", "-p", "--no-color", commit.parent, commit.sha)
    out = git(clone, "patch-id", "--stable", input=patch)
    return out.split()[0] if out.split() else "empty"


def _diffstat(clone: Path, commit: ChainCommit) -> dict[str, int]:
    stat = {"files": 0, "insertions": 0, "deletions": 0}
    if commit.empty:
        return stat
    out = git(clone, "diff-tree", "--shortstat", "--no-color", commit.parent, commit.sha).strip()
    for pattern, key in (
        (r"(\d+) files? changed", "files"),
        (r"(\d+) insertions?", "insertions"),
        (r"(\d+) deletions?", "deletions"),
    ):
        match = re.search(pattern, out)
        if match:
            stat[key] = int(match.group(1))
    return stat


def compare_chains(clone: Path, before: list[ChainCommit], after: list[ChainCommit]) -> list[dict]:
    """Per-PR provenance: clean (identical patch) or edited; append-only message check; shrink events.

    Membership is compared by PR identity, not position.
    """
    before_by_pr = {c.pr: c for c in before if c.pr is not None}
    after_by_pr = {c.pr: c for c in after if c.pr is not None}
    rows: list[dict] = [
        {"pr": None, "status": "unidentified", "after": c.sha, "subject": c.subject} for c in after if c.pr is None
    ]
    for pr in sorted(set(before_by_pr) | set(after_by_pr)):
        old, new = before_by_pr.get(pr), after_by_pr.get(pr)
        if old is None or new is None:
            rows.append({"pr": pr, "status": "missing_before" if old is None else "missing_after"})
            continue
        old_id, new_id = _patch_id(clone, old), _patch_id(clone, new)
        changed = old_id != new_id
        old_stat, new_stat = _diffstat(clone, old), _diffstat(clone, new)
        old_message = old.message.rstrip()
        new_message = new.message.rstrip()
        preserved = new_message.startswith(old_message)
        explanation = new_message[len(old_message) :].strip() if preserved else None
        # A shrink event: the commit became empty, lost whole files, or lost more than half of its
        # insertions (at least twenty lines) while its content changed.
        shrink = (new.empty and not old.empty) or (
            changed
            and not new.empty
            and (
                new_stat["files"] < old_stat["files"]
                or old_stat["insertions"] - new_stat["insertions"] >= max(20, old_stat["insertions"] // 2)
            )
        )
        rows.append(
            {
                "pr": pr,
                "status": "edited" if changed else "clean",
                "before": old.sha,
                "after": new.sha,
                "empty_before": old.empty,
                "empty_after": new.empty,
                "diffstat_before": old_stat,
                "diffstat_after": new_stat,
                "message_preserved": preserved,
                "explanation": explanation,
                "shrink": shrink,
            }
        )
    return rows


def owners_of(clone: Path, chain: list[ChainCommit], path: str, deadline: float | None = None) -> list[int]:
    """Constituent PRs whose commit touches ``path`` (file-level ownership, as Bors attributes it).

    ``chain`` is usually linear; a conflict's chain is the replayed clean prefix followed by the input
    chain's conflicting commit, so each commit is then judged against its own parent."""
    if not chain or not path:
        return []
    if all(c.parent == p.sha for p, c in zip(chain, chain[1:], strict=False)):
        span = f"{chain[0].parent}..{chain[-1].sha}"
        shas = set(git(clone, "rev-list", span, "--", path, deadline=deadline).split())
        return [c.pr for c in chain if c.sha in shas and c.pr is not None]
    return [
        c.pr
        for c in chain
        if c.pr is not None
        and git(clone, "diff-tree", "--name-only", "-r", c.parent, c.sha, "--", path, deadline=deadline).strip()
    ]


def pr_number(source_pr: str) -> int:
    """``owner/repo#N`` to ``N``."""
    from .mixed_identity import from_source_pr

    return from_source_pr(source_pr)


def review_size_violations(clone: Path, base: str, tip: str, large_refactors=frozenset()) -> list[dict]:
    """The staging member review-size policy on each commit of ``base..tip`` against its parent.

    Staging (TauCetiTools ``ci_candidate_workflow.member_size_policy``) measures each member's commit as
    it sits in the batch chain against that commit's parent, with the shared ``ci_git.pr_guards`` this
    also measures admission (``diff_guard``); so a repair that splits a member's change inside the batch
    counts.
    One ``{pr, commit, parent, violations}`` per commit that fails; an unreadable chain yields nothing
    (``chain.validate`` reports it) and an unmeasurable diff is left to CI. A commit whose
    ``(pr, accepted_head)`` is in ``large_refactors`` (an admin-labelled large refactor, from the
    task's members) is measured without the three size caps, as staging measures it.
    """
    try:
        commits = read_chain(clone, base, tip)
    except RuntimeError:
        return []
    found = []
    with diff_guard.ci_git.repository_reader(clone) as reader:
        for commit in commits:
            if commit.empty:
                continue
            try:
                result = diff_guard.ci_git.pr_guards(
                    reader,
                    commit.parent,
                    commit.sha,
                    scope=False,
                    large_refactor=(commit.pr, commit.accepted_head) in large_refactors,
                )
            except ValueError:
                continue
            if result["violations"]:
                found.append(
                    {"pr": commit.pr, "commit": commit.sha, "parent": commit.parent, "violations": result["violations"]}
                )
    return found


def chain_report(
    clone: Path,
    base: str,
    prior_tip: str | None,
    tip: str,
    members: list[str],
    *,
    prior_base: str | None = None,
    large_refactors=frozenset(),
) -> dict:
    """The queue's result checks on a proposed chain, as one JSON-ready record.

    ``validate`` is ``chain.validate`` (members by PR identity, single-parent history on ``base``,
    trailers, count); ``compare`` is ``chain.compare`` against the prior chain ``prior_base..prior_tip``
    (append-only messages, provenance per member), the controller's own order of checks. ``unexplained``
    lists the members whose content changed without an appended explanation, which the plan says the
    same attempt must add. ``review_size`` is the staging member review-size policy on each commit
    against its parent (``review_size_violations``); a commit it rejects is a problem, since staging
    would reject the chain. ``ok`` is the validation verdict together with the append-only and
    review-size checks; a missing explanation alone does not make it false.
    """
    prior_base = prior_base or base
    record: dict = {"base": base, "tip": tip, "prior_base": prior_base, "prior_tip": prior_tip}
    problems: list[str] = []
    try:
        validation = chain_tool.validate(clone, base, tip, members)
        record["validate"] = validation.to_dict()
        problems += [f"{v.code}: {v.detail}" for v in validation.violations]
    except chain_tool.ChainError as error:
        record["validate"] = {"ok": False, "error": str(error)}
        problems.append(f"validate: {error}")
    unexplained: list[str] = []
    edited: list[str] = []
    if prior_tip and prior_tip != tip:
        try:
            comparison = chain_tool.compare(clone, prior_base, prior_tip, base, tip)
            record["compare"] = comparison.to_dict()
            problems += [f"{v.code}: {v.detail}" for v in comparison.violations]
            for member in comparison.members:
                if member.provenance == chain_tool.EDITED:
                    edited.append(member.source_pr)
                if member.content_changed and member.message_preserved and not member.explanation.strip():
                    unexplained.append(member.source_pr)
        except chain_tool.ChainError as error:
            record["compare"] = {"ok": False, "error": str(error)}
            problems.append(f"compare: {error}")
    elif prior_tip == tip:
        record["compare"] = {"ok": True, "unchanged": True}
    record["review_size"] = review_size_violations(clone, base, tip, large_refactors)
    for entry in record["review_size"]:
        member = f"#{entry['pr']}" if entry["pr"] is not None else "a commit"
        problems += [
            f"review-size: {member} (commit {entry['commit'][:12]} against its parent): {violation}"
            for violation in entry["violations"]
        ]
    record["edited"] = edited
    record["unexplained"] = unexplained
    record["problems"] = problems
    record["ok"] = not problems
    return record


CONFLICT_MARKER = re.compile(r"^(?:<{7}|>{7})(?: |$)", re.M)


def apply_conflict(worktree: Path, prefix: str, commit: str) -> list[str]:
    """Check the worktree out at the clean ``prefix`` with ``commit`` applied onto it as the queue's
    replay computes it (``git merge-tree`` with the commit's parent as merge base): the merged files,
    with conflict markers in the conflicting ones, in the working tree. HEAD stays at the prefix and
    no rebase, cherry-pick or merge is in progress, and no explanation from an earlier task is left.
    Returns the conflicting paths."""
    (worktree / LISTINGS_DIR / EXPLANATION_FILE).unlink(missing_ok=True)
    parent = git(worktree, "rev-parse", "--verify", f"{commit}^").strip()
    outcome = chain_tool.merge_trees(worktree, prefix, commit, merge_base=parent)
    git(worktree, "checkout", "--quiet", "--force", "--detach", prefix)
    git(worktree, "read-tree", "-u", "--reset", outcome.tree)
    return list(outcome.conflict_paths)


def commit_resolution(
    clone: Path, worktree: Path, prefix: str, commit: str, paths: list[str], large_refactors=frozenset()
) -> tuple[str, dict]:
    """The worker's own commit of an agent's conflict resolution, and the report on it.

    The tree is the worktree's files as ``git add --all`` stages them, read through a private index
    and the clone's own Git directory, so the worktree's HEAD, index and refs, and any commit, rebase or
    reset the agent made, are never read. The parent is the clean ``prefix``; the message is the
    conflicting ``commit``'s own (title, trailers) with the agent's explanation from ``EXPLANATION_FILE``
    appended, and the author is that commit's. The worktree is then checked out at the new commit.
    ``problems`` names leftover conflict markers in ``paths`` and a review-size violation;
    ``unexplained`` the member when the explanation is missing."""
    gitdir = git(clone, "rev-parse", "--absolute-git-dir").strip()
    scope = (f"--git-dir={gitdir}", f"--work-tree={worktree}")
    with tempfile.TemporaryDirectory() as scratch:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(scratch) / "index")}
        git(worktree, *scope, "read-tree", prefix, env=env)
        # `git add` refuses an exclude pathspec that names a path `.gitignore` already ignores, as
        # TauCeti's does `.lake`; stage everything else, then drop `.lake` whichever way it was kept out.
        git(worktree, *scope, "add", "--all", "--", ".", env=env)
        git(worktree, *scope, "rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", ".lake", env=env)
        tree = git(worktree, *scope, "write-tree", env=env).strip()
    original = chain_tool.read_commit(clone, commit)
    explanation_file = worktree / LISTINGS_DIR / EXPLANATION_FILE
    explanation = explanation_file.read_text(errors="replace").strip() if explanation_file.is_file() else ""
    message = original.message.rstrip() + "\n" + (f"\n{explanation}\n" if explanation else "")
    # Dated like the original, so the same files and explanation always make the same commit (a delivery
    # retry after a restart commits the worktree again and must submit the commit it verified).
    sha = chain_tool.commit_tree(
        clone,
        tree,
        prefix,
        message,
        (original.author_name, original.author_email),
        author_date=original.author_date,
        committer_date=original.author_date,
    )
    git(worktree, "checkout", "--quiet", "--force", "--detach", sha)
    if git(worktree, "rev-parse", "HEAD").strip() != sha:
        raise RuntimeError(f"the worktree could not be checked out at the resolved commit {sha[:12]}")
    return sha, resolution_report(clone, prefix, sha, original, paths, large_refactors, explained=bool(explanation))


def recommit_resolution(
    clone: Path,
    stored: str,
    prefix: str,
    commit: str,
    paths: list[str],
    large_refactors=frozenset(),
    *,
    made_on: str | None = None,
) -> tuple[str, dict] | None:
    """An earlier accepted resolution ``stored`` of ``commit``, committed again on the clean ``prefix``
    as ``commit_resolution`` would commit the same files and explanation: its tree and message, the
    conflicting commit's author and date. The worker's replay dates its commits when it runs, so a
    rerun's prefix has the same tree under another SHA. None when ``stored`` is not a resolution of
    ``commit`` on a prefix with ``prefix``'s tree (missing, foreign or otherwise mismatched); the report
    is ``commit_resolution``'s. The worktree is not touched.

    With ``made_on``, ``stored`` resolved ``commit`` on a commit with ``made_on``'s tree instead (the
    rebase target, by the lookahead in ``repair_lookahead``): its change is merged onto ``prefix``, and
    None when that merge conflicts."""
    try:
        resolved = chain_tool.read_commit(clone, stored)
        original = chain_tool.read_commit(clone, commit)
        parent_tree = chain_tool.tree_of(clone, resolved.parents[0]) if len(resolved.parents) == 1 else None
    except chain_tool.ChainError:
        return None
    if parent_tree != chain_tool.tree_of(clone, made_on or prefix) or not resolved.message.startswith(
        original.message.rstrip() + "\n"
    ):
        return None
    tree = resolved.tree
    if made_on is not None:
        merged = chain_tool.merge_trees(clone, prefix, stored, merge_base=resolved.parents[0])
        if not merged.clean:
            return None
        tree = merged.tree

    def recommit(parent: str, tree: str) -> str:
        return chain_tool.commit_tree(
            clone,
            tree,
            parent,
            resolved.message,
            (original.author_name, original.author_email),
            author_date=original.author_date,
            committer_date=original.author_date,
        )

    # Only a commit made exactly as the worker makes one (author, committer and dates) is reused, not
    # one an agent made with `git commit` and pointed a ref at.
    if recommit(resolved.parents[0], resolved.tree) != stored:
        return None
    sha = recommit(prefix, tree)
    explained = bool(chain_tool.appended_text(original.message, resolved.message).strip())
    return sha, resolution_report(clone, prefix, sha, original, paths, large_refactors, explained=explained)


def resolution_report(
    clone: Path, prefix: str, sha: str, original, paths: list[str], large_refactors, *, explained: bool
) -> dict:
    """``commit_resolution``'s report on the resolved commit ``sha`` of ``original`` on ``prefix``."""
    commit = original.sha
    problems = []
    for path in paths:
        blob = git(clone, "cat-file", "-p", f"{sha}:{path}", check=False)
        if CONFLICT_MARKER.search(blob):
            problems.append(f"conflict-markers: `{path}` still contains conflict markers")
    review = review_size_violations(clone, prefix, sha, large_refactors)
    for entry in review:
        problems += [f"review-size: the resolved commit against its parent: {v}" for v in entry["violations"]]
    source_pr = original.source_pr or commit
    return {
        "base": prefix,
        "tip": sha,
        "resolved": commit,
        "review_size": review,
        "edited": [source_pr],
        "unexplained": [] if explained else [source_pr],
        "problems": problems,
        "ok": not problems,
    }


# ----------------------------------------------------------------------------------------------
# Host state, worktrees and the artifact pool


def host_state(where: Path | None = None) -> dict:
    load = os.getloadavg()
    target = where if where is not None and where.exists() else Path.home()
    usage = shutil.disk_usage(str(target))
    return {
        "time": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "load_1m": round(load[0], 1),
        "load_5m": round(load[1], 1),
        "load_15m": round(load[2], 1),
        "disk_free_gb": round(usage.free / 1e9, 1),
        "cpus": os.cpu_count(),
    }


def create_worktree(clone: Path, sha: str, path: Path) -> None:
    if path.exists():
        remove_worktree(clone, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    git(clone, "worktree", "add", "--detach", str(path), sha)


def remove_worktree(clone: Path, path: Path) -> None:
    if path.exists():
        lake = path / ".lake"
        if lake.is_dir() and not lake.is_symlink():
            packages = lake / "packages"
            if packages.is_symlink():
                packages.unlink()
            shutil.rmtree(lake, ignore_errors=True)
        git(clone, "worktree", "remove", "--force", str(path), check=False)
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
    git(clone, "worktree", "prune", check=False)


def checkout_worktree(clone: Path, sha: str, path: Path) -> bool:
    """A detached worktree at ``sha``; an existing one is re-pointed so its ``.lake`` outputs stay warm.

    Returns True when a worktree was reused. The worktree belongs to the harness alone: tracked
    changes left by a previous agent are discarded (its result is already retained under a ref) and
    untracked files other than ``.lake`` are removed.
    """
    if path.is_dir() and git(path, "rev-parse", "--is-inside-work-tree", check=False).strip() == "true":
        git(path, "checkout", "--quiet", "--force", "--detach", sha)
        git(path, "clean", "-fdq", "-e", ".lake", check=False)
        return True
    create_worktree(clone, sha, path)
    return False


def link_shared_packages(worktree: Path, seed_packages: Path) -> None:
    """Share one extracted Mathlib (and the other dependencies) across worktrees.

    When every batch pins the same Mathlib revision and toolchain, the seed's ``.lake/packages`` is
    read-only for every build; this stands in for the workers' shared Mathlib view
    (docs/shared-mathlib.md) without the overlay.
    """
    lake = worktree / ".lake"
    lake.mkdir(exist_ok=True)
    target = lake / "packages"
    if target.is_symlink() or target.exists():
        if target.is_symlink():
            target.unlink()
        else:
            shutil.rmtree(target)
    target.symlink_to(seed_packages)
    # The sandbox binds a packages link's target only when the worker recorded it, outside the
    # checkout and every bind (repair_sandbox.linked_packages), and only a target that may be shared
    # at all: a parent worktree's `.lake/packages` is build state the parent's build could have
    # replaced by a link elsewhere before this call.
    record = repair_sandbox.packages_record(worktree)
    record.parent.mkdir(parents=True, exist_ok=True)
    shared = Path(seed_packages)
    record.write_text(f"{shared}\n" if repair_sandbox.shareable_packages(shared) else "")


def lake_env(root: Path, base_env: dict | None = None, *, cache_root: Path | None = None) -> dict:
    """The workers' artifact-cache environment: the public service and a private artifact pool."""
    root.mkdir(parents=True, exist_ok=True)
    config = root / "lake.toml"
    if not config.exists():
        config.write_text(
            f'[[cache.service]]\nname = "{CACHE_SERVICE}"\nkind = "s3"\n'
            f'artifactEndpoint = "https://{CACHE_DOMAIN}/artifacts"\n'
            f'revisionEndpoint = "https://{CACHE_DOMAIN}/revisions"\n'
        )
    env = dict(os.environ if base_env is None else base_env)
    env["LAKE_CONFIG"] = str(config)
    env["LAKE_CACHE_DIR"] = str((cache_root or root) / "lake-cache")
    env["LAKE_ARTIFACT_CACHE"] = "1"
    env["LAKE_RESTORE_ARTIFACTS"] = "1"
    # The workers' own Mathlib cache: fetches run in the sandbox, which may write it (repair_sandbox).
    env[repair_sandbox.MATHLIB_CACHE_VARIABLE] = str((cache_root or root) / "mathlib-cache")
    env.pop("TAUCETI_PR_CACHE_MISS", None)
    return env


LAKE_ENV_KEYS = ("LAKE_CONFIG", "LAKE_CACHE_DIR", "LAKE_ARTIFACT_CACHE", "LAKE_RESTORE_ARTIFACTS")


def prune_pool(
    root: Path, shared: Path | None = None, *, drop_revisions: tuple[str, ...] = (), newer_than: float | None = None
) -> dict:
    """Drop built outputs from the private artifact pool, keeping the published base mappings.

    Lake stores every artifact a build produces into ``LAKE_CACHE_DIR`` (hardlinked with the worktree's
    ``.lake/build``), so a 110-PR candidate adds about 13 GB per build. After a base group is finished
    the pool keeps only artifacts named by a ``revisions/*/*.jsonl`` mapping or shared by hardlink with
    the seed cache (``~/.cache/lake``), and ``outputs/`` entries whose artifact is gone are removed.
    ``drop_revisions`` also forgets the mappings of bases that are finished with (their artifacts are
    then pruned too); ``newer_than`` protects artifacts a running build may still be writing. Freed
    bytes count only files with no other hardlink: a built output also linked from a worktree frees
    nothing until that worktree goes.
    """
    pool = root / "lake-cache"
    shared = shared or Path.home() / ".cache" / "lake"
    dropped = 0
    for mapping in (pool / "revisions").glob("*/*.jsonl"):
        if any(mapping.stem.startswith(rev) for rev in drop_revisions if rev):
            mapping.unlink()
            dropped += 1
    referenced: set[str] = set()
    for mapping in (pool / "revisions").glob("*/*.jsonl"):
        for line in mapping.read_text(errors="replace").splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, list) and len(row) >= 2 and isinstance(row[1], str):
                referenced.add(row[1])
    removed = removed_bytes = kept = 0
    artifacts = pool / "artifacts"
    if artifacts.is_dir():
        for path in artifacts.iterdir():
            if path.name in referenced:
                kept += 1
                continue
            twin = shared / "artifacts" / path.name
            try:
                if twin.exists() and os.path.samefile(path, twin):
                    kept += 1
                    continue
                stat = path.stat()
                if newer_than is not None and stat.st_mtime >= newer_than:
                    kept += 1
                    continue
                path.unlink()
                removed += 1
                removed_bytes += stat.st_size if stat.st_nlink == 1 else 0
            except OSError:
                continue
    stale = 0
    outputs = pool / "outputs"
    if outputs.is_dir():
        for entry in outputs.glob("*/*.json"):
            try:
                data = json.loads(entry.read_text()).get("data")
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(data, str) and not (artifacts / data).exists():
                entry.unlink(missing_ok=True)
                stale += 1
    return {
        "removed": removed,
        "freed_gb": round(removed_bytes / 1e9, 2),
        "kept": kept,
        "stale_outputs_removed": stale,
        "revisions_dropped": dropped,
    }


def run_logged(argv: list[str], cwd: Path, log: Path, env: dict | None = None, timeout: float | None = None) -> dict:
    """Run a command with output to ``log``; return rc, seconds and the host load around it."""
    before = host_state(cwd)
    started = time.monotonic()
    log.parent.mkdir(parents=True, exist_ok=True)
    timed_out = False
    with log.open("ab") as handle:
        handle.write(f"$ {' '.join(argv)}\n".encode())
        handle.flush()
        try:
            proc = subprocess.run(
                argv, cwd=cwd, env=env, stdout=handle, stderr=subprocess.STDOUT, timeout=timeout, check=False
            )
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            rc, timed_out = 124, True
        except OSError as error:
            handle.write(f"{error}\n".encode())
            rc = 127
    return {
        "rc": rc,
        "seconds": round(time.monotonic() - started, 1),
        "timed_out": timed_out,
        "load_before": before,
        "load_after": host_state(cwd),
        "log": str(log),
    }


def strip_log(text: str) -> list[str]:
    lines = []
    for raw in text.splitlines():
        line = ANSI.sub("", raw)
        line = STAMP.sub("", line)
        lines.append(line.rstrip())
    return lines


def parse_lake_build_log(text: str) -> dict:
    """Module counts from a `lake build` log: built, replayed/restored, failed and canceled jobs."""
    lines = strip_log(text)
    counts = {"built": 0, "replayed": 0, "fetched": 0, "failed_modules": [], "canceled": 0, "total_jobs": None}
    for line in lines:
        if "] Built TauCeti" in line:
            counts["built"] += 1
        elif "] Replayed TauCeti" in line:
            counts["replayed"] += 1
        elif "] Fetched TauCeti" in line or "] Restored TauCeti" in line or "] Unpacked TauCeti" in line:
            counts["fetched"] += 1
        elif "] Canceled " in line:
            counts["canceled"] += 1
        failed = FAILED_MODULE.match(line)
        if failed and failed.group(1) not in counts["failed_modules"]:
            counts["failed_modules"].append(failed.group(1))
        match = re.search(r"\[\d+/(\d+)\]", line)
        if match:
            counts["total_jobs"] = int(match.group(1))
    return counts


# ----------------------------------------------------------------------------------------------
# Warm artifacts (network: the Lake cache service)


MAPPING_MISSING = "outputs not found for revision"  # lake's message for a revision the service has no mapping for
# The unaudited scope: the public service under `--repo <repository>-unaudited`, where a staging run whose
# build passed but whose audits or lints failed publishes the outputs it built (TauCetiTools pr-build.yml,
# publish-unaudited-candidate-cache). Candidate code built them in CI's sandbox and no audit passed on them,
# so they have the repair cache's trust, not the public cache's: a fetch from here is a pool seed
# (`_note_seed`), never exempt like a public one.
UNAUDITED_SERVICE = "tauceti-unaudited"
UNAUDITED_SUFFIX = "-unaudited"


def _fetch_mapping(
    worktree: Path,
    revision: str,
    env: dict,
    logdir: Path,
    *,
    repository: str,
    lake: tuple[str, ...],
    mappings_only: bool,
    service: str | None = None,
) -> dict:
    """One ``lake cache get --rev=<revision>`` (from ``service``, default the public one); the verdict reads this run's output only.

    The log is appended to (``run_logged``), and a task's preparation runs again on every claim of
    the task, so the file holds the output of earlier fetches too. Production repair 2 (2026-11-05)
    judged the rebase target unpublished because an earlier run's "outputs not found" for another
    revision was still in the file, although its own fetch had exited 0 and downloaded the artifacts.
    """
    service = CACHE_SERVICE if service is None else service
    public = service == CACHE_SERVICE
    log = logdir / (f"cache-get-{revision[:12]}.log" if public else f"cache-get-{service}-{revision[:12]}.log")
    offset = log.stat().st_size if log.exists() else 0
    if service == UNAUDITED_SERVICE:
        lake_service, scope = CACHE_SERVICE, repository + UNAUDITED_SUFFIX
    else:
        lake_service, scope = service, repository
    argv = [*lake, "cache", "get", "--service", lake_service, "--repo", scope, f"--rev={revision}"]
    if mappings_only:
        argv.append("--mappings-only")
    fetch = run_logged(
        repair_sandbox.sandboxed_fetch(argv, worktree, env),
        worktree,
        log,
        env=env,
        timeout=600 if mappings_only else 1800,
    )
    with log.open("rb") as handle:
        handle.seek(offset)
        text = handle.read().decode(errors="replace")
    fetch["revision"] = revision
    fetch["service"] = service
    fetch["mapping_found"] = fetch["rc"] == 0 and MAPPING_MISSING not in text
    fetch["artifacts_downloaded"] = text.count("downloaded artifact")
    if fetch["mapping_found"]:
        fetch["reason"] = None
    elif MAPPING_MISSING in text:
        fetch["reason"] = f"no published cache mapping for {revision[:12]}"
    else:
        fetch["reason"] = f"lake cache get --rev={revision[:12]} exited {fetch['rc']}"
    if fetch["reason"] and not public:
        fetch["reason"] = f"{service}: {fetch['reason']}"
    return fetch


def _note_seed(env: dict, fetch: dict, worktree: Path) -> None:
    """Record an online fetch in the batch pool's seed ledger (``repair_cache.record_seed``).

    With candidate-writable packages every fetch is recorded, the public one included, since the fetch
    loaded code candidate code may have written, which could fetch anything and print anything. With the
    read-only seed only Lake itself runs and its output is the worker's to read: a repair-cache fetch is
    recorded unless it found no mapping; a public one is not, since only trusted CI writes that cache."""
    from tauceti_queue.repair_cache import record_seed, seeded_packages

    packages = "seed" if seeded_packages(worktree, env) else "private"
    if packages == "seed":
        missing = not fetch.get("mapping_found") and "no published cache mapping" in str(fetch.get("reason"))
        if fetch.get("service") == CACHE_SERVICE or missing:
            return
    record_seed(env, str(fetch["service"]), str(fetch["revision"]), packages=packages)


def note_mathlib_fetch(env: dict, worktree: Path) -> None:
    """Record Mathlib's ``lake exe cache get`` in the seed ledger: it runs the cache executable from the
    worktree's packages, which candidate code may have rebuilt."""
    from tauceti_queue.repair_cache import record_seed, seeded_packages

    record_seed(env, "mathlib", "", packages="seed" if seeded_packages(worktree, env) else "private")


def first_parent_ancestors(worktree: Path, revision: str, count: int) -> list[str]:
    """Up to ``count`` first-parent ancestors of ``revision``, newest first; empty when the history is
    not in the repository (a shallow fetch) or the commit is a root."""
    if count <= 0:
        return []
    out = git(worktree, "rev-list", "--first-parent", f"--max-count={count}", f"{revision}~1", check=False)
    return [line.strip() for line in out.splitlines() if line.strip()]


def _artifact_candidates(
    worktree: Path, base: str, fallbacks: tuple[str, ...], ancestors: int
) -> list[tuple[str, int | None]]:
    """``(revision, distance)`` to ask the cache for, newest first: ``base`` (distance 0), its first-parent
    ancestors (distance 1, 2, ...), then any fallback not on that walk (distance ``None``)."""
    candidates: list[tuple[str, int | None]] = [(base, 0)]
    for distance, sha in enumerate(first_parent_ancestors(worktree, base, ancestors), 1):
        if sha != base:
            candidates.append((sha, distance))
    seen = {sha for sha, _ in candidates}
    for revision in fallbacks:
        if revision and revision not in seen:
            candidates.append((revision, None))
            seen.add(revision)
    return candidates


def _skipped_summary(attempts: list[dict], base: str) -> list[str]:
    """Why the revisions tried before the restored one (or all of them) were passed over: the requested
    revisions each by name, the walked ancestors as one entry."""
    reasons: list[str] = []
    walked = [a for a in attempts if a["reason"] and a["distance"] not in (0, None)]
    for attempt in attempts:
        if not attempt["reason"]:
            continue
        if attempt["distance"] in (0, None):
            reasons.append(attempt["reason"])
        elif attempt is walked[0]:
            if len(walked) == 1:
                reasons.append(f"{attempt['reason']} (1 commit behind {base[:12]})")
            else:
                failed = sum(1 for a in walked if a["rc"] != 0 and "exited" in a["reason"])
                reasons.append(
                    f"no published cache mapping for the {len(walked)} first-parent ancestors of {base[:12]} "
                    f"from {walked[0]['revision'][:12]} back to {walked[-1]['revision'][:12]}"
                    + (f" ({failed} of the fetches exited nonzero)" if failed else "")
                )
    return reasons


def _warm_fetches(
    worktree: Path,
    warm: tuple[tuple[str, str], ...],
    env: dict,
    fetch_env: dict,
    logdir: Path,
    *,
    repository: str,
    lake: tuple[str, ...],
) -> list[dict]:
    """Every ``(service, revision)`` of ``warm``, without repeats, each restoring its outputs when it has a mapping."""
    attempts: list[dict] = []
    for service, revision in dict.fromkeys((service, revision) for service, revision in warm if revision):
        fetch = _fetch_mapping(
            worktree,
            revision,
            fetch_env,
            logdir,
            repository=repository,
            lake=lake,
            mappings_only=False,
            service=service,
        )
        fetch["distance"] = None
        attempts.append(fetch)
        _note_seed(env, fetch, worktree)
    return attempts


def rewarm_unaudited(
    worktree: Path,
    artifacts: dict | None,
    env: dict,
    logdir: Path,
    *,
    repository: str,
    lake: tuple[str, ...],
) -> list[dict]:
    """Ask the unaudited scope again for the warm revisions it had no outputs for when the task began.

    The queue opens a repair as soon as staging reports its failure, while that run's publisher is
    still uploading what it built (TauCetiTools pr-build.yml, publish-unaudited-candidate-cache), so
    the task's first lookup usually misses. Asked again just before the verification build, which
    starts long after, the same revision restores the failed attempt's outputs into the pool and the
    build compiles only what the agent changed. Returns the fetches made (none when nothing missed).
    """
    missed = [
        str(attempt["revision"])
        for attempt in (artifacts or {}).get("warm_attempts") or ()
        if attempt.get("service") == UNAUDITED_SERVICE and not attempt.get("mapping_found") and attempt.get("revision")
    ]
    if not missed:
        return []
    from tauceti_queue.repair_cache import downloads

    with downloads(env) as fetch_env:
        return _warm_fetches(
            worktree,
            tuple((UNAUDITED_SERVICE, revision) for revision in dict.fromkeys(missed)),
            env,
            fetch_env,
            logdir,
            repository=repository,
            lake=lake,
        )


def prepare_artifacts(
    worktree: Path,
    base: str,
    env: dict,
    logdir: Path,
    build_timeout: float,
    *,
    repository: str = DEFAULT_REPOSITORY,
    candidate: str | None = None,
    fallbacks: tuple[str, ...] = (),
    ancestors: int = 0,
    mathlib_cache: bool = False,
    lake: tuple[str, ...] = ("lake",),
    preferred: tuple[tuple[str, str], ...] = (),
    warm: tuple[tuple[str, str], ...] = (),
    build: bool = True,
    fetch: bool = True,
) -> dict:
    """Warm artifacts the way the plan's default source does: main's cache at the base, then an
    incremental build of the batch's modules. Returns timings, module counts and ``available``.

    ``available`` is the plan's "artifacts could be prepared": a mapping was found and restored, and
    the incremental build ran to completion. The build may well fail (a repair task exists because
    modules fail); only a fetch failure, no published mapping or a build that did not complete
    (timeout, missing ``lake``) make the artifacts unavailable. ``mathlib_cache`` first runs
    ``lake exe cache get`` for the dependencies, as the workers do before PR repair.

    The cache is asked for the newest revision it has among ``base`` (the revision the build runs
    on), up to ``ancestors`` of its first-parent ancestors walking back from it, and ``fallbacks``
    (further revisions, in order, that are not on that walk: the stale batch base of a rebase whose
    target is older than the walk, or the rebase target of a repair whose base is stale), stopping at
    the first that answers. ``cache_revision`` records which one was restored, ``cache_distance`` how
    many commits behind ``base`` it is (``None`` for a fallback off the walk), ``cache_attempts`` every
    fetch tried and ``cache_skipped`` why the revisions before it were passed over. ``candidate``
    probes whether the failed candidate's own outputs were published (measurement only).
    ``preferred`` are ``(service, revision)`` fetches tried before all of these (the workers' repair
    namespace, ``repair_publish.preferred``); ``cache_service`` records the service of the restored
    mapping. ``warm`` are ``(service, revision)`` fetches that all run before those, each that has a
    mapping restoring its outputs (``warm_attempts`` records every one, ``warmed_from`` the revisions
    that had a mapping, in order); Lake keys the outputs by input trace, so the fetches add to one
    another and a later one never displaces an artifact for a different input. A warm hit makes the
    artifacts available even when no other revision is published (``cache_revision`` is then the
    first warmed revision). ``build=False`` fetches only, so ``available`` rests on the fetch alone:
    streaming callers build afterwards, known audit/lint repairs build during verification after
    the agent edits, and rebase tasks build the resulting chain after replay.

    ``fetch=False`` is a batch tree a previous task built with the same toolchain and dependencies
    (``repair_cleanup.adopt``): the tree's own ``.lake`` is the warm state and Lake compiles what
    changed (``warm_tree``), so there is no Mathlib cache, ``preferred`` or public fetch. The ``warm``
    fetches still run: the tree holds only what its earlier tasks built, and a ``pre_rebase`` builds
    nothing, so without them a ``prepare`` on the head's tip recompiles every module the head changed
    although the head's tip is published (batch 1362, 2026-11-27). A warm miss only means Lake
    compiles that module.
    """
    record: dict = {}
    seconds = 0.0
    reasons: list[str] = []
    unmapped: str | None = None  # why no revision's mapping was restored, unless the unaudited scope has one
    from tauceti_queue.repair_cache import downloads

    # The unaudited scope's fetches run last, in a download view of their own: Lake reads a revision map it
    # already holds locally whatever the scope asked, so in a shared view a later repair or public lookup of
    # the same revision would restore the unaudited map under a trusted service's name; and the pool keeps
    # the records it already has for an input, so the repair and public records restored first win.
    unaudited = tuple(item for item in warm if item[0] == UNAUDITED_SERVICE)
    warm = tuple(item for item in warm if item[0] != UNAUDITED_SERVICE)
    if not fetch:
        record.update(warm_tree=True, cache_revision=None, cache_attempts=[], warm_attempts=[], warmed_from=[])
        if warm:
            with downloads(env) as fetch_env:
                warm_attempts = _warm_fetches(worktree, warm, env, fetch_env, logdir, repository=repository, lake=lake)
            record["warm_attempts"] = warm_attempts
            record["warmed_from"] = [fetch["revision"] for fetch in warm_attempts if fetch["mapping_found"]]
            seconds += sum(fetch["seconds"] for fetch in warm_attempts)
    else:
        with downloads(env) as fetch_env:
            if mathlib_cache:
                deps = run_logged(
                    repair_sandbox.sandboxed_fetch([*lake, "exe", "cache", "get"], worktree, fetch_env),
                    worktree,
                    logdir / "cache-get-mathlib.log",
                    fetch_env,
                    1800,
                )
                record["mathlib_cache"] = deps
                note_mathlib_fetch(env, worktree)
                seconds += deps["seconds"]
                if deps["rc"] != 0:
                    reasons.append(f"lake exe cache get exited {deps['rc']}")
            warm_attempts = _warm_fetches(worktree, warm, env, fetch_env, logdir, repository=repository, lake=lake)
            seconds += sum(fetch["seconds"] for fetch in warm_attempts)
            warmed = [fetch for fetch in warm_attempts if fetch["mapping_found"]]
            record["warm_attempts"] = warm_attempts
            record["warmed_from"] = [fetch["revision"] for fetch in warmed]
            tried = {(fetch["service"], fetch["revision"]) for fetch in warm_attempts}
            attempts: list[dict] = []
            candidates = [
                (service, revision, None)
                for service, revision in preferred
                if revision and (service, revision) not in tried
            ] + [
                (CACHE_SERVICE, revision, distance)
                for revision, distance in _artifact_candidates(worktree, base, fallbacks, ancestors)
            ]
            for service, revision, distance in candidates:
                fetch = _fetch_mapping(
                    worktree,
                    revision,
                    fetch_env,
                    logdir,
                    repository=repository,
                    lake=lake,
                    mappings_only=False,
                    service=service,
                )
                fetch["distance"] = distance
                attempts.append(fetch)
                seconds += fetch["seconds"]
                _note_seed(env, fetch, worktree)
                if fetch["mapping_found"]:
                    break
            found = attempts[-1] if attempts[-1]["mapping_found"] else None
            record["base_cache"] = attempts[-1]
            if found is None and warmed:
                found = warmed[0]
            record["cache_attempts"] = attempts
            record["cache_revision"] = found["revision"] if found else None
            record["cache_distance"] = found["distance"] if found else None
            record["cache_service"] = found["service"] if found else None
            record["cache_skipped"] = _skipped_summary(attempts, base)
            if found is None:
                unmapped = "; ".join(record["cache_skipped"])
            if candidate:
                own = _fetch_mapping(
                    worktree, candidate, fetch_env, logdir, repository=repository, lake=lake, mappings_only=True
                )
                own["published"] = own["mapping_found"]
                _note_seed(env, own, worktree)
                record["candidate_outputs_published"] = own
                seconds += own["seconds"]
    if unaudited:
        restored = set(record.get("warmed_from") or ()) | {record.get("cache_revision")}
        pending = tuple(item for item in unaudited if item[1] not in restored)
        if pending:
            with downloads(env) as fetch_env:
                extra = _warm_fetches(worktree, pending, env, fetch_env, logdir, repository=repository, lake=lake)
            seconds += sum(attempt["seconds"] for attempt in extra)
            hits = [attempt for attempt in extra if attempt["mapping_found"]]
            record["warm_attempts"] = [*(record.get("warm_attempts") or ()), *extra]
            record["warmed_from"] = [*(record.get("warmed_from") or ()), *(attempt["revision"] for attempt in hits)]
            if fetch and record.get("cache_revision") is None and hits:
                record.update(cache_revision=hits[0]["revision"], cache_distance=None, cache_service=hits[0]["service"])
                unmapped = None
    if unmapped is not None:
        reasons.append(unmapped)
    if build and not reasons:
        built = run_logged(
            repair_sandbox.sandboxed_lake([*lake, "build", "--iofail"], worktree, env),
            worktree,
            logdir / "prepare-build.log",
            env=env,
            timeout=build_timeout,
        )
        built.update(parse_lake_build_log(Path(built["log"]).read_text(errors="replace")))
        record["incremental_build"] = built
        seconds += built["seconds"]
        if built["timed_out"]:
            reasons.append(f"incremental build did not complete within {build_timeout:.0f}s")
        elif built["rc"] == 127:
            reasons.append("lake could not be run")
    record["seconds"] = round(seconds, 1)
    record["available"] = not reasons
    record["unavailable_reason"] = "; ".join(reasons) if reasons else None
    return record


# ----------------------------------------------------------------------------------------------
# Prompt


LISTINGS_DIR = ".tauceti-repair"
LISTINGS_FILE = "members.jsonl"  # one JSON object per member, in chain order
CHECK_FILE = "check"  # the agent's one validation command, written beside the listings
GUARDS_FILE = "ci_git.py"  # the shared PR-level diff guards the check script runs on each commit
EXPLANATION_FILE = "explanation.md"  # a conflict resolution's explanation, appended to the commit by the worker
BUILD_FILE = repair_tools.BUILD_FILE  # builds only the named modules, one Lake build at a time
SHELL_LIMIT_SECONDS = 2 * 3600  # a repair agent's foreground shell limit (the fleet's rounds default to an hour)
# Seconds any one command a repair agent runs may take, builds excepted (``repair_agent_tools.unlimited``;
# ``repair_task.RunnerConfig.command_limit``). Over two weeks of repair transcripts (37,193 agent commands),
# the non-build commands' 99.9th percentile was under two minutes, and every one over ten minutes was a
# runaway: whole-library scripts and imports, `git log -S` in Mathlib, unbounded `lake env lean`.
COMMAND_LIMIT_SECONDS = 600
MEMBER_STATES = ("replayed", "conflicting", "pending")

HARD_RULES = (
    "The aim is that every constituent PR's mathematics lands as its author intended, compiled and checked. "
    "A duplicate name or similar API does not make a contribution redundant when its universes, hypotheses, "
    "or conclusions are more general. Preserve that generality by reusing or extending the existing API; "
    "editing the existing mathematics is within repair scope, even when another PR owns its file. "
    "Do not discard a different-universe construction merely because main has a same-universe version. "
    "Only describe a contribution as redundant when all of its mathematical content is already covered. "
    "Hard rules: no `sorry`, no `native_decide`, no new axioms, no `set_option` (banned throughout Tau Ceti), "
    "no silenced linters."
)
PROTECTED_PATHS = (
    "`lakefile.toml`, `lake-manifest.json`, `lean-toolchain`, `scripts/`, `.github/` or anything under `.lake/`"
)


@dataclasses.dataclass
class PromptContext:
    """What the prompt says about the batch beyond its diagnostics and commits."""

    repository: str
    base: str  # the base the result must be on (for a rebase conflict: the target base)
    kind: str = "repair"  # repair | rebase_conflict | pre_rebase | prepare
    origin: str = ""  # one sentence: where this batch came from and why it is here
    suspects: list[int] = dataclasses.field(default_factory=list)
    suspect_heads: dict[int, str] = dataclasses.field(default_factory=dict)
    named_modules: list[str] = dataclasses.field(default_factory=list)
    conflict: dict | None = (
        None  # rebase_conflict, pre_rebase: {member, commit, paths, onto, previous_base, clean_prefix_tip}
    )
    feedback: str | None = None  # a validation report from a rejected attempt
    prepass: str | None = None  # rebase conflicts: what the numproj pre-pass did (``repair_numproj``)
    members: list[dict] = dataclasses.field(
        default_factory=list
    )  # recorded members: source_pr, accepted_head, provenance, title
    instruction: str = AGENT_INSTRUCTION  # the plan's instruction; the service sends it with the task
    artifacts_cold: bool = False  # no warm artifacts: the agent's first build starts from nothing
    artifacts_reason: str | None = None  # ``prepare_artifacts``'s ``unavailable_reason`` when cold
    worker_verifies: bool = False  # worker owns the final full suite; agent checks are scoped
    check_findings_known: bool = False  # cached artifacts fetched; CI already supplied the failures
    listings_path: Path | None = None  # where the member listings and the check script are written
    shell_limit: int = SHELL_LIMIT_SECONDS  # what the prompt says about the foreground shell limit
    command_limit: int = COMMAND_LIMIT_SECONDS  # what it says about the limit on any other command; 0: none
    repair_context: object | None = None  # ``repair_context.compute``'s result: ownership, collisions and ripples
    pre_rebased: bool = False  # prepare: the chain is the batch's pre-rebase on the head's tip ``base``
    scope_failure_only: bool = False  # compilation passed; only the trusted scope-policy verdict failed


def command_limit_sentence(seconds: float, builds: str | None = None) -> str:
    """What the prompt says about the limit on each command that is not a build (empty without one);
    ``builds`` names the build commands, by default `lake build` and the listings' scripts."""
    if not seconds:
        return ""
    builds = builds or f"`lake build`, `{LISTINGS_DIR}/{BUILD_FILE}`, `check`, `check-findings`"
    return (
        f"The worker kills any other command after {seconds / 60:g} minutes, whatever the program (Python, a shell "
        f"loop, `find`, `grep -r`, `lake env lean`): builds ({builds}) are the only long commands. For imports, "
        f"{repair_agent_tools.IMPORT_QUERIES}; do not write scripts that walk, parse or import the whole library. "
    )


def _pr_list(prs: list[int]) -> str:
    return ", ".join("#" + str(p) for p in prs)


def path_to_module(path: str) -> str | None:
    """``TauCeti/A/B.lean`` to ``TauCeti.A.B``; None for anything that is not a Lean source path."""
    return path[:-5].replace("/", ".") if path.endswith(".lean") and "/" in path else None


def listings_path(worktree: Path) -> Path:
    """Where ``compose_prompt`` writes the member listings: ``.tauceti-repair/members.jsonl`` in the
    worktree, with the check script beside it, excluded from Git through the repository's
    ``info/exclude`` (shared by all its worktrees) so no recipe the agent runs, ``git add -A``
    included, can commit them. The ``git clean`` of ``checkout_worktree`` leaves ignored files alone;
    both files are rewritten for every prompt, so a stale copy is overwritten, never read."""
    exclude = git(worktree, "rev-parse", "--git-path", "info/exclude", check=False).strip()
    if exclude:
        exclude_path = Path(exclude) if os.path.isabs(exclude) else worktree / exclude
        pattern = f"/{LISTINGS_DIR}/"
        try:
            existing = exclude_path.read_text() if exclude_path.exists() else ""
            if pattern not in existing.splitlines():
                exclude_path.parent.mkdir(parents=True, exist_ok=True)
                with exclude_path.open("a") as handle:
                    handle.write(("" if not existing or existing.endswith("\n") else "\n") + pattern + "\n")
        except OSError:
            pass  # the listing is still written; the prompt tells the agent the files are ignored
    return worktree / LISTINGS_DIR / LISTINGS_FILE


def _members_by_number(context: PromptContext) -> dict[int, dict]:
    by_number: dict[int, dict] = {}
    for member in context.members:
        try:
            by_number[pr_number(str(member.get("source_pr")))] = member
        except (ValueError, IndexError):
            continue
    return by_number


def conflict_position(context: PromptContext, chain: list[ChainCommit]) -> int | None:
    """The chain index of the conflicting member of a rebase conflict, None when there is none."""
    conflict = context.conflict if context.kind in REBASE_KINDS else None
    member = (conflict or {}).get("member")
    if not member or "#" not in str(member):
        return None
    try:
        number = pr_number(str(member))
    except ValueError:
        return None
    return next((i for i, c in enumerate(chain) if c.pr == number), None)


def landed_on_main(context: PromptContext, chain: list[ChainCommit], clone: Path) -> dict[int, str | None]:
    """The members whose PR has landed on ``main`` outside the queue, with the landing commit when
    known: from the recorded members' ``landed_externally`` flag when the service sends one (a commit
    SHA or a boolean), from the conflict diagnostics' ``landed_on_base`` entries (what the queue's own
    replay found in the target's history), else derived from the commits between the batch's base and
    the target whose subject ends in ``(#N)`` for a member's PR number. Empty for a repair, whose base
    is the target."""
    conflict = context.conflict or {}
    previous = conflict.get("previous_base") if context.kind in REBASE_KINDS else None
    numbers = {c.pr for c in chain if c.pr is not None}
    landed: dict[int, str | None] = {}
    flagged = False
    for number, member in _members_by_number(context).items():
        flag = member.get("landed_externally")
        if flag:
            flagged = True
            if number in numbers:
                landed[number] = flag if isinstance(flag, str) and re.fullmatch(r"[0-9a-f]{40}", flag) else None
    for entry in conflict.get("landed_on_base") or []:
        if not isinstance(entry, dict):
            continue
        try:
            number = pr_number(str(entry.get("source_pr") or ""))
        except ValueError:
            continue
        commit = entry.get("commit")
        if number in numbers and landed.get(number) is None:
            landed[number] = commit if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit) else None
    if not previous or previous[:12] == context.base[:12]:
        return landed
    subjects = git(clone, "log", "--format=%H%x00%s", f"{previous}..{context.base}", check=False)
    for line in subjects.splitlines():
        sha, _, subject = line.partition("\x00")
        match = SUBJECT_PR.search(subject)
        if not match:
            continue
        number = int(match.group(1))
        if number in numbers and (not flagged or number in landed) and landed.get(number) is None:
            landed[number] = sha
    return landed


def member_records(
    context: PromptContext, chain: list[ChainCommit], landed: dict[int, str | None] | None = None
) -> list[dict]:
    """The listings file's records, one per constituent commit in chain order: ``position`` (1-based),
    ``commit`` (the commit's SHA in the chain the task started from), ``pr``, ``title``,
    ``accepted_head``, ``provenance`` (the recorded member's, when known), ``landed_on_main`` (the
    commit that landed the PR on ``main`` outside the queue, else null) and, for a rebase conflict,
    ``state``: ``replayed`` before the conflicting member, ``conflicting`` at it, ``pending`` after."""
    by_number = _members_by_number(context)
    stop = conflict_position(context, chain)
    landed = landed or {}
    records = []
    for index, commit in enumerate(chain):
        member = by_number.get(commit.pr) if commit.pr is not None else None
        record = {
            "position": index + 1,
            "commit": commit.sha,
            "pr": commit.pr,
            "title": (member or {}).get("title") or re.sub(r"\s*\(#\d+\)\s*$", "", commit.subject),
            "accepted_head": commit.accepted_head or (member or {}).get("accepted_head"),
            "provenance": (member or {}).get("provenance"),
            "landed_on_main": (landed.get(commit.pr) or "landed") if commit.pr in landed else None,
        }
        if (member or {}).get("no_repair"):
            record["no_repair"] = True
        if (member or {}).get("large_refactor") and record["accepted_head"] == (member or {}).get("accepted_head"):
            record["large_refactor"] = True
        if stop is not None:
            record["state"] = (
                MEMBER_STATES[0] if index < stop else MEMBER_STATES[1] if index == stop else MEMBER_STATES[2]
            )
        from .mixed_identity import SourceNumber

        if isinstance(commit.pr, SourceNumber):
            record["source_pr"] = commit.pr.source_pr
        records.append(record)
    return records


CHECK_SCRIPT = '''"""Check the repaired chain in this worktree: prints the first problem, or `ok`.

Written by the queue's repair worker; it verifies what the queue's own validation will: a linear
chain on the target commit, one commit per recorded member in the recorded order, the `Source-PR:`
and `Accepted-Head:` trailers and the ` (#N)` subject suffix kept, every original message preserved
as a prefix of the new one, no rebase in progress and a clean working tree; then what staging's
member review-size policy will: each member's commit against its parent within the caps.
"""
{guard}import json
import re
import subprocess
import sys
from pathlib import Path

TARGET = {target!r}
REPOSITORY = {repository!r}
HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
TRAILER = re.compile(r"^(Source-PR|Accepted-Head):\\s*(.+?)\\s*$")


def fail(problem: str) -> None:
    print(problem)
    sys.exit(1)


def git(*args: str) -> str:
    result = subprocess.run(["git", "-C", str(ROOT), *args], text=True, capture_output=True)
    if result.returncode:
        fail(f"git {{' '.join(args)}} failed: {{result.stderr.strip()}}")
    return result.stdout


def trailers(message: str) -> dict:
    found = {{}}
    for line in message.splitlines():
        match = TRAILER.match(line)
        if match:
            found.setdefault(match.group(1), []).append(match.group(2))
    return found


sys.path.insert(0, str(HERE))
try:
    import ci_git  # the shared PR-level diff guards, copied beside this script from the worker's TauCetiTools
except ImportError:
    ci_git = None


def guards(shas: list, exempt=frozenset()) -> dict:
    """The staging member review-size policy on each commit against its parent: `{{sha: (parent,
    result)}}`, with no result where it cannot be measured here (the worker measures it again)."""
    measured = {{}}
    try:
        with ci_git.repository_reader(ROOT) as reader:
            for sha in shas:
                parent = git("rev-parse", f"{{sha}}^").strip()
                try:
                    measured[sha] = (
                        parent, ci_git.pr_guards(reader, parent, sha, scope=False, large_refactor=sha in exempt)
                    )
                except ValueError:
                    measured[sha] = (parent, None)
    except (AttributeError, OSError, subprocess.SubprocessError):
        pass
    return measured


if sys.argv[1:2] == ["--size"]:
    if len(sys.argv) != 3:
        fail("usage: check --size <commit>")
    sha = git("rev-parse", "--verify", f"{{sys.argv[2]}}^{{{{commit}}}}").strip()
    # An admin-labelled large refactor (its member record says so) is measured without the size caps.
    listed = [json.loads(line) for line in (HERE / "members.jsonl").read_text().splitlines() if line.strip()]
    large = {{
        (m.get("source_pr") or f"{{REPOSITORY}}#{{m['pr']}}", m["accepted_head"])
        for m in listed
        if m.get("large_refactor")
    }}
    found = trailers(git("show", "-s", "--format=%B", sha))
    claimed = (found.get("Source-PR") or [], found.get("Accepted-Head") or [])
    exempt = {{sha}} if [len(x) for x in claimed] == [1, 1] and (claimed[0][0], claimed[1][0]) in large else set()
    parent, result = guards([sha], exempt).get(sha, ("", None))
    print(json.dumps({{"commit": sha, "parent": parent, **(result or {{"error": "not measurable"}})}}, indent=1))
    sys.exit(1 if result is None or result["violations"] else 0)
members = [json.loads(line) for line in (HERE / "members.jsonl").read_text().splitlines() if line.strip()]
for state in ("rebase-merge", "rebase-apply"):
    path = git("rev-parse", "--git-path", state).strip()
    if (Path(path) if Path(path).is_absolute() else ROOT / path).exists():
        fail("a rebase is still in progress: finish it with `git rebase --continue`")
if git("status", "--porcelain", "--untracked-files=no").strip():
    fail("the working tree has uncommitted changes")
if subprocess.run(["git", "-C", str(ROOT), "merge-base", "--is-ancestor", TARGET, "HEAD"], check=False).returncode:
    fail(f"HEAD is not on top of the target commit {{TARGET[:12]}}")
shas = git("rev-list", "--reverse", "--first-parent", f"{{TARGET}}..HEAD").split()
if len(shas) != len(members):
    fail(f"{{len(shas)}} commits on {{TARGET[:12]}} for {{len(members)}} recorded members")
for member, sha in zip(members, shas):
    where = f"position {{member['position']}}, commit {{sha[:12]}}"
    parents, subject, message = git("show", "-s", "--format=%P%x00%s%x00%B", sha).split("\\x00", 2)
    if len(parents.split()) != 1:
        fail(f"{{where}}: a merge commit; the chain must be linear")
    found = trailers(message)
    expected_pr = member.get("source_pr") or f"{{REPOSITORY}}#{{member['pr']}}"
    if found.get("Source-PR") != [expected_pr]:
        fail(f"{{where}}: expected one `Source-PR: {{expected_pr}}` trailer (recorded order), found {{found.get('Source-PR')}}")
    if found.get("Accepted-Head") != [member["accepted_head"]]:
        fail(f"{{where}}: expected one `Accepted-Head: {{member['accepted_head']}}` trailer, found {{found.get('Accepted-Head')}}")
    original = git("show", "-s", "--format=%B", member["commit"])
    suffix = f" (#{{member['pr']}})"
    if original.split("\\n", 1)[0].endswith(suffix) and not subject.endswith(suffix):
        fail(f"{{where}}: the subject no longer ends in `{{suffix}}`")
    if not message.rstrip().startswith(original.rstrip()):
        fail(f"{{where}}: the original message of {{member['commit'][:12]}} is not a prefix of the new one")
# Staging's member review-size policy: each member's commit against its parent in this chain.
measured = guards(shas, {{sha for member, sha in zip(members, shas) if member.get("large_refactor")}})
for member, sha in zip(members, shas):
    parent, result = measured.get(sha, ("", None))
    if result is not None and result["violations"]:
        fail(
            f"position {{member['position']}}, commit {{sha[:12]}} (#{{member['pr']}}): the staging review-size "
            f"policy measures this commit against its parent {{parent[:12]}} and rejects it: "
            + " ".join(result["violations"])
            + " Split the change inside this member's commit (for example a long new file into smaller "
            "files), or leave the member out."
        )
print("ok")
'''


def check_script(target: str, repository: str) -> str:
    return repair_tools.interpreter_line() + CHECK_SCRIPT.format(
        target=target, repository=repository, guard=repair_tools.interpreter_guard()
    )


def resolving(context: PromptContext) -> bool:
    """Whether the task resolves one conflicting commit, whose result is the working tree."""
    return context.kind in REBASE_KINDS and bool((context.conflict or {}).get("commit"))


def write_listings(
    context: PromptContext, chain: list[ChainCommit], landed: dict[int, str | None] | None = None
) -> str:
    """Write the member listings, the build script and (except for a conflict, whose result is the
    working tree) the chain check script beside ``context.listings_path``; the display path of the
    listings for the prompt."""
    assert context.listings_path is not None
    directory = context.listings_path.parent
    directory.mkdir(parents=True, exist_ok=True)
    context.listings_path.write_text(
        "".join(json.dumps(public(record), sort_keys=False) + "\n" for record in member_records(context, chain, landed))
    )
    if not resolving(context):
        check = directory / CHECK_FILE
        check.write_text(check_script(context.base, context.repository))
        check.chmod(0o755)
        # The check script's review-size guard: the same shared `ci_git` the worker's own check imports.
        (directory / GUARDS_FILE).write_bytes(Path(diff_guard.ci_git.__file__).read_bytes())
    repair_tools.write_build_script(directory, worker_verifies=context.worker_verifies)
    return (
        f"{LISTINGS_DIR}/{LISTINGS_FILE}"
        if context.listings_path.parts[-2:] == (LISTINGS_DIR, LISTINGS_FILE)
        else str(context.listings_path)
    )


def finding_paths(findings: dict) -> list[str]:
    """Every file the diagnostics name, in their order, without repeats."""
    paths: list[str] = []
    for error in findings.get("compiler_errors") or []:
        paths.append(error["path"])
    paths += [module_to_path(m) for m in findings.get("failed_modules") or []]
    for duplicate in findings.get("duplicate_declarations") or []:
        paths += [module_to_path(m) for m in duplicate["modules"]]
    for collision in findings.get("import_collisions") or []:
        paths += [module_to_path(collision["module"]), module_to_path(collision["other_module"])]
    for finding in (findings.get("lint") or {}).get("findings") or []:
        path = finding.get("path") or (
            declaration_module(finding["declaration"]) if finding.get("declaration") else None
        )
        if path:
            paths.append(path)
    for finding in findings.get("other") or []:
        if finding.get("module"):
            paths.append(finding["module"])
    return list(dict.fromkeys(p for p in paths if p))


def _owner_text(owners: list[int], chain: list[ChainCommit]) -> str:
    """Who in the batch modifies a file, with the commit to edit: ``PR #N's commit `sha` modifies this
    file``, or that no commit of the batch does."""
    by_pr = {c.pr: c for c in chain if c.pr is not None}
    if not owners:
        return "no commit of this batch modifies this file"
    named = [f"PR #{p}'s commit `{by_pr[p].sha[:12]}`" if p in by_pr else f"PR #{p}'s commit" for p in owners]
    if len(named) == 1:
        return f"{named[0]} modifies this file"
    return " and ".join(named) + " modify this file"


def _removal(clone: Path, parent: str, sha: str, path: str, deadline: float | None = None) -> tuple[str, str]:
    """How ``sha`` removed ``path`` against ``parent``, and the new path if Git has one: ``moved this file to
    `new` `` for an exact rename, Git's guess with its similarity for an inexact one, or ``deleted this
    file``. Both are empty when it did not remove it."""
    args = ("diff-tree", "-r", "-M", "--name-status", "--no-commit-id", parent, sha)
    # Paths as they are, not quoted when they have a letter outside ASCII.
    out = git(clone, "-c", "core.quotePath=false", *args, check=False, deadline=deadline)
    for row in out.splitlines():
        fields = row.split("\t")
        if len(fields) == 3 and fields[0].startswith("R") and fields[1] == path:
            if fields[0] == "R100":
                return f"moved this file to `{fields[2]}`", fields[2]
            similar = f"{int(fields[0][1:])}% similar, not an exact match"
            return f"removed this file, which Git records as renamed to `{fields[2]}` ({similar})", fields[2]
        if len(fields) == 2 and fields[0] == "D" and fields[1] == path:
            return "deleted this file", ""
    return "", ""


def removal_text(
    clone: Path, chain: list[ChainCommit], path: str, deadline: float | None = None, moves: int = 3
) -> str | None:
    """Who removed a module that has no source: the last commit of the batch that moved or deleted it, or
    else the commit of the batch's base that did. None when neither is found, as for a module that never
    existed, and when the batch's tip has the file. A new path that the tip lacks is said to be missing too,
    with who removed it, for up to ``moves`` moves. Git is killed at ``deadline``, which covers all its
    calls."""

    def at_tip(file: str) -> bool:
        return bool(git(clone, "ls-tree", "--name-only", chain[-1].sha, "--", file, deadline=deadline))

    def onward(new: str) -> str:
        if not new or at_tip(new):
            return ""
        later = removal_text(clone, chain, new, deadline, moves - 1) if moves > 1 else None
        return f"; `{new}` is missing too" + (f" ({later})" if later else "")

    if not chain or at_tip(path):
        return None
    owners = owners_of(clone, chain, path, deadline)
    for commit in reversed(chain):
        if commit.pr is None or commit.pr not in owners:
            continue
        removal, new = _removal(clone, commit.parent, commit.sha, path, deadline)
        if removal:
            return f"PR #{commit.pr}'s commit `{commit.sha[:12]}` {removal}{onward(new)}"
    args = ("log", "-1", "--diff-filter=D", "--format=%H%x00%s", chain[0].parent, "--", path)
    found = git(clone, *args, check=False, deadline=deadline).strip()
    if "\x00" not in found:
        return None
    sha, subject = found.split("\x00", 1)
    removal, new = _removal(clone, f"{sha}^", sha, path, deadline)
    if removal:
        text = f"{_owner_text(owners, chain)}; the base's commit `{sha[:12]}` ({subject[:120]})"
        return f"{text} {removal}, below this batch{onward(new)}"
    return None


def compiler_error_line(clone: Path, chain: list[ChainCommit], error: dict) -> str:
    """The prompt's line for a compiler error: its file, with the line and column when it has one, and
    who modifies the file, or for a missing source who moved or deleted it."""

    def removed(source: str) -> str | None:
        try:
            return removal_text(clone, chain, source)
        except Exception:  # an optional hint: without it the repair goes on
            return None

    path = str(error.get("path") or "")
    file = path if path.endswith(".lean") else module_to_path(path)
    line = int(error.get("line") or 0)
    where = f"{path}:{line}:{error.get('column', 0)}" if line else path
    if error.get("reason") == "missing_source":
        owner = removed(file) or _owner_text(owners_of(clone, chain, file), chain)
    else:
        owner = _owner_text(owners_of(clone, chain, file), chain)
        if absent := MISSING_IMPORT.search(str(error.get("message") or "")):
            if text := removed(absent[1]):
                owner += f"); missing `{absent[1]}` ({text}"
    return f"- `{where}` ({owner})"


def _inline_listing(context: PromptContext, chain: list[ChainCommit], landed: dict[int, str | None]) -> list[str]:
    """The member listings in the prompt itself, for a prompt composed without a worktree to write
    the listings file into (the experiment's prompt preview)."""
    lines = [
        "",
        "## Constituent commits (oldest first)",
        "",
        "Each line: commit, PR, title, recorded accepted head"
        + (", state" if conflict_position(context, chain) is not None else "")
        + ".",
        "",
    ]
    for record in member_records(context, chain, landed):
        line = f"- `{record['commit'][:12]}` #{record['pr']}: {record['title']} (`Accepted-Head: {record['accepted_head']}`"
        if record.get("provenance"):
            line += f", {record['provenance']}"
        if record.get("state"):
            line += f", {record['state']}"
        lines.append(line + ")")
    return lines


def _hours_text(seconds: int) -> str:
    words = {
        1: "one",
        2: "two",
        3: "three",
        4: "four",
        5: "five",
        6: "six",
        8: "eight",
        12: "twelve",
        24: "twenty-four",
    }
    if seconds % 3600 == 0 and seconds // 3600 in words:
        return f"{words[seconds // 3600]}-hour"
    if seconds % 60 == 0:
        return f"{seconds // 60}-minute"
    return f"{seconds}-second"


# What every task's prompt says about the build cache: the worker has fetched it, the agent never does.
CACHE_SENTENCE = (
    "The worker has already placed in `.lake` every build artifact it could find (the repair cache's outputs for "
    "this batch and the revisions near it, then the public cache); do not run `lake exe cache get`, "
    "`lake cache get` or any other cache fetch yourself. When the task replays a batch onto a queue head, the "
    "public cache has nothing for the target commit, which is not on `main` yet: that miss is expected and is not "
    "a reason to stop. Proceed to build incrementally. `lake`, `lean` and `elan` run offline in the build "
    "sandbox, from your current directory in this worktree: only the worktree and the toolchains are visible "
    "and only `.lake` is writable, so keep scratch files under `.lake/`. Run them by name, never by a "
    "toolchain path."
)

# The one sentence the prompt says about the worker's checks (``repair_audit``): a fact, not a request.
AUDIT_SENTENCE = (
    f"`{LISTINGS_DIR}/{BUILD_FILE}` with no module arguments and the worker's verification also run CI's audits and "
    "lints; the task cannot be submitted until they pass."
)


def _pre_rebase_verification(context: PromptContext, check_command: str | None) -> list[str]:
    """A pre-rebase's "Verifying locally" (decision 153, S1): scoped checks of the resolution only. The
    chain is not built, checked or repaired as a whole until the batch is the head, on `main`, and the
    head's tip below it may fail its own checks."""
    lines = []
    if check_command:
        lines += [
            f"`{check_command}` checks the commit's form: trailers kept, the original message a prefix of the new "
            "one, a clean working tree. It prints the first problem, or `ok`. Run it before you finish.",
            "",
        ]
    if context.listings_path is not None:
        lines += [
            f"Check the files you resolved with `{LISTINGS_DIR}/{BUILD_FILE} <Module.Name>`: it builds only those "
            "modules. That is all the checking this task needs.",
            "",
        ]
    if context.artifacts_cold:
        lines += [
            "The build is cold: the worker found no warm artifacts"
            + (f" ({context.artifacts_reason})" if context.artifacts_reason else "")
            + ", so a scoped build may take long. Build only the modules you touched.",
            "",
        ]
    lines += [
        "Do not run a whole-library `lake build`, the audits or the environment lint, and do not fix anything "
        "outside the conflict: the worker submits this resolution without a whole-library build, and the batch is "
        "built, checked and repaired once it is the head, on `main`. A failure in the head's own commits below "
        "the prefix is the head's to fix, not this batch's.",
        "",
        CACHE_SENTENCE,
        f"Run scoped checks in the foreground: shell commands have a {_hours_text(context.shell_limit)} limit. "
        + command_limit_sentence(context.command_limit)
        + "Do not use `--fail-fast`.",
        "",
        HARD_RULES,
    ]
    return lines


def _verification_section(
    context: PromptContext, findings: dict, base_short: str, check_command: str | None
) -> list[str]:
    conflict = context.conflict if context.kind in REBASE_KINDS else None
    lines = ["", "## Verifying locally", ""]
    if context.kind == "pre_rebase":
        return lines + _pre_rebase_verification(context, check_command)
    if not context.worker_verifies and not resolving(context):
        lines += [
            "Fold fixups and finalize all commit-message explanations before the final whole-library build. "
            "That lets the worker start publishing outputs for the final revision while audits and lint run.",
            "",
        ]
    if check_command:
        lines += [
            f"`{check_command}` verifies the chain: linear on `{base_short}`, exactly one commit per `Source-PR` trailer "
            "in the recorded order with the trailers and the ` (#N)` subjects kept, every original message preserved as "
            "a prefix of the new one, and a clean working tree. It prints the first problem, or `ok`. Run it before you "
            "finish.",
            "",
        ]
    if context.worker_verifies:
        lines += [
            "The worker owns final verification. Repair the reported findings first; do not run a whole-library "
            "build, the full audit suite or the full environment lint in the agent turn. "
            "Cached outputs may still need unpacking, and Lake checks their input traces.",
            "",
            f"Run `{LISTINGS_DIR}/check-findings`: it builds the finding modules and your edited modules, "
            "then runs the reported linters or the ownership-only check. These are advisory checks, "
            "not a claim that the entire batch passes. The worker checks the downstream closure of your "
            "edits in its final whole-library verification.",
            "",
            "After the focused checks" + (" and the chain check" if check_command else "") + ", return your summary. "
            "The worker runs the whole-library build and all of staging's audits and lints before submission "
            "and sends every remaining finding back as diagnostics. "
            "If a targeted checker is unavailable, report that and return after scoped compilation; "
            "do not replace it with the full suite.",
            "",
            CACHE_SENTENCE,
            f"Run scoped checks in the foreground: shell commands have a {_hours_text(context.shell_limit)} limit. "
            + command_limit_sentence(context.command_limit)
            + "Do not use `--fail-fast`.",
            "",
            HARD_RULES,
            "",
            "Finish the focused work synchronously. Summarize the fixes in their owning PR commits and "
            "the exit status of each focused check; full verification is the worker's next step.",
        ]
        return lines
    scoped = (
        [
            "",
            f"Check a fix with `{LISTINGS_DIR}/{BUILD_FILE} <Module.Name>` first (add `--dependents` to include the "
            "modules that import it): it builds only those modules and waits for any other build in this checkout "
            "to finish. Run the whole-library `lake build --iofail` only as the final verdict.",
            "",
            AUDIT_SENTENCE,
        ]
        if context.listings_path is not None
        else []
    )
    limit = _hours_text(context.shell_limit)
    foreground = (
        f"Long builds are fine to run in the foreground: shell commands have a {limit} limit, and if one times out, "
        "rerun the same command in the same checkout, completed modules are kept. "
        + command_limit_sentence(context.command_limit)
    ).rstrip()
    if context.artifacts_cold:
        modules = [
            m
            for m in (path_to_module(p) for p in [*((conflict or {}).get("paths") or []), *finding_paths(findings)])
            if m
        ]
        modules = list(dict.fromkeys(modules))
        first = (
            " Build only the modules you touched first: " + " and ".join(f"`lake build {m}`" for m in modules[:4]) + "."
            if modules
            else " Build only the modules you touched first (`lake build <Module.Name>`)."
        )
        lines += [
            "The build is cold: the worker found no warm artifacts"
            + (f" ({context.artifacts_reason})" if context.artifacts_reason else "")
            + ", so nothing of Mathlib or of this batch is built in `.lake`, and a whole-library `lake build --iofail` "
            "starts from nothing and may take hours. Do not start with it."
            + first
            + " Judge each by its exit status; the queue's CI builds the whole library once you return. Run a full "
            "`lake build --iofail` only after the conflict is resolved and only if time allows. "
            + foreground
            + " "
            + CACHE_SENTENCE
            + " Do not use `--fail-fast`.",
            *scoped,
        ]
    elif context.kind in REBASE_KINDS:
        lines += [
            "Artifacts are warm: the worker fetched the available cache outputs into `.lake` without building "
            "the original chain. Resolve the conflict first, then build the result with `lake build --iofail` "
            "and judge it by its exit status; cached outputs are reused when their inputs still match. "
            + foreground
            + " "
            + CACHE_SENTENCE
            + " Do not use `--fail-fast`.",
            *scoped,
        ]
    elif context.check_findings_known:
        lines += [
            "Artifacts were fetched into the cache without a discovery build or audit pass: CI already supplied "
            "the located audit/lint findings above. Start by repairing those findings; do not repeat a whole-library "
            "discovery pass before editing. Cached outputs may still need unpacking, and Lake checks their input traces. "
            "Use the scoped build helper to check your edits, then run the whole-library `lake build --iofail` and "
            "audits to validate the repaired chain. "
            + foreground
            + " "
            + CACHE_SENTENCE
            + " Do not use `--fail-fast`.",
            *scoped,
        ]
    else:
        lines += [
            "Artifacts are warm: Mathlib and every module of this batch that compiled are already built in `.lake`, so "
            "`lake build --iofail` (whole library, incremental, as CI runs it) rebuilds only the failing modules and their "
            "dependents. Run it and judge it by its exit status. "
            + foreground
            + " "
            + CACHE_SENTENCE
            + " Do not use `--fail-fast`.",
            *scoped,
        ]
    lines += [
        "",
        HARD_RULES,
        "",
        "Work synchronously to completion in this turn; nothing resumes you. Finish with a short summary of what you "
        "changed in which PR's commit and the exit status of the final `lake build"
        + (" <Module.Name>` commands" if context.artifacts_cold else " --iofail`")
        + ".",
    ]
    return lines


def _positions(first: int, last: int) -> str:
    return f"position {first}" if first == last else f"positions {first} to {last}"


def _rebase_sections(
    context: PromptContext, chain: list[ChainCommit], clone: Path, base_short: str, where: str | None
) -> tuple[list[str], list[str]]:
    """What happened and the conflict evidence of a rebase conflict, naming every git ref once.

    ``chain`` is the clean prefix replayed onto the target followed by the one conflicting commit; the
    commits after it are the worker's to replay, so the prompt does not name them."""
    conflict = context.conflict or {}
    previous = (conflict.get("previous_base") or "")[:12]
    paths = conflict.get("paths") or []
    stop = conflict_position(context, chain)
    commit = chain[stop] if stop is not None else None
    commit_text = f"PR #{commit.pr}'s commit `{commit.sha[:12]}`" if commit else "the conflicting commit"
    in_paths = " with conflicts in " + ", ".join(f"`{p}`" for p in paths) if paths else " with conflicts"
    prefix = (conflict.get("clean_prefix_tip") or context.base)[:12]
    pre = context.kind == "pre_rebase"
    target = (
        f"the tip `{base_short}` of the head batch ahead of it" if pre else f"the current `main` commit `{base_short}`"
    )
    cleanly = (
        f" The {stop} commit{'s' if stop != 1 else ''} before it replayed cleanly and {'are' if stop != 1 else 'is'} "
        f"at `{prefix}`."
        if stop
        else " Nothing replayed before it."
    )
    happened = [
        "## What happened",
        "",
        f"The queue is replaying this batch, one squash commit per pull request, from its base `{previous}` onto "
        f"{target} with git. The replay stopped at {commit_text}{in_paths}.{cleanly} Your job is to resolve that "
        "one commit: make its change apply on top of the commits before it, as its author intended. The worker "
        "commits your resolution and replays the rest of the batch itself; a later conflict is a separate request."
        + (
            f" The target is not `main`: `{base_short}` is what `main` becomes when the head lands, so this is the next "
            "head's expected base, and the head's CI round may still change it. Resolve the textual conflict only: "
            "the head's own commits below it are not yours to fix, and this batch is built and repaired once it is "
            "the head, on `main`."
            if pre
            else ""
        )
        + (f" {context.origin}" if context.origin else ""),
        "",
        f"You are in a private, detached Git worktree of {context.repository}. HEAD is `{prefix}`, and the working "
        f"tree holds {commit_text} applied onto it, with git's conflict markers in the conflicting files. No "
        "rebase, cherry-pick or merge is in progress.",
    ]
    if context.prepass:
        happened += ["", context.prepass]
    evidence = [
        "",
        "## Conflict evidence",
        "",
        f"- base, the batch's previous base: `{previous}`",
        f"- target, the head's tip: `{base_short}`" if pre else f"- target, the current `main`: `{base_short}`",
        f"- clean prefix, HEAD: `{prefix}` ({_positions(1, stop)} replayed onto the target)"
        if stop
        else f"- clean prefix, HEAD: the target `{prefix}`",
    ]
    if commit is not None:
        title = member_records(context, chain)[stop]["title"]
        evidence.append(
            f"- conflicting commit: `{commit.sha[:12]}` (PR #{commit.pr}, {_positions(stop + 1, stop + 1)}: {title})"
        )
    for path in paths:
        owners = owners_of(clone, chain, path)
        evidence.append(
            f"- `{path}`: {_owner_text(owners, chain)}, and the target has changed it since the batch's base"
        )
    if where:
        evidence.append(
            f"- the clean prefix and the conflicting commit with their `position`, `commit`, `pr`, `title`, "
            f"`accepted_head`, `provenance` and `state` (`replayed` or `conflicting`): `{where}`, one JSON object per "
            "line, in chain order (ignored by Git)"
        )
    return happened, evidence


def _no_repair_section(context: PromptContext, chain: list[ChainCommit]) -> list[str]:
    """The "Do not edit" section: members whose authors opted out of repair (``no_repair``), and those
    the queue already withdrew that way (``withdrawn``), which stay empty commits."""
    from .mixed_identity import SourceNumber

    by_number = _members_by_number(context)
    mixed = any(isinstance(number, SourceNumber) for number in by_number)
    titles = {c.pr: c.subject for c in chain if c.pr is not None}
    guarded = [n for n, m in by_number.items() if m.get("no_repair") and n in titles]
    if not guarded:
        return []
    lines = [
        "## Do not edit",
        "",
        "These PRs must not be edited: their authors opted out of repair (`dont-repair-in-queue`), or they change "
        "control files outside the native path policy. Do not change their content or their messages:",
        "",
    ]
    for number in guarded:
        state = " (withdrawn: keep it an empty commit)" if by_number[number].get("withdrawn") else ""
        reference = by_number[number].get("source_pr") if mixed else f"#{number}"
        lines.append(f"- {reference} {by_number[number].get('title') or titles[number]}{state}")
    lines += [
        "",
        "If making the batch build needs a change to one of them, do not make it: reduce that member to an empty "
        "commit instead (its content removed, its message kept) and append to its message, as its explanation, which "
        "other PR, file and finding made the change necessary, one per line:",
        "",
        (
            "    Interacting-PR: <the other member's exact Source-PR value>"
            if mixed
            else "    Interacting-PR: #<the other PR>"
        ),
        "    Interacting-File: <path of the file>",
        "    Finding: <conflict, duplicate declaration, rename ripple or build error>: <one sentence>",
        "",
        "The queue withdraws such a PR and tells its author; repair the rest of the batch as usual, without it.",
        "",
    ]
    return lines


def _result_section(context: PromptContext, base_short: str) -> list[str]:
    if resolving(context):
        return [
            "",
            "## The result",
            "",
            "The result is the files in this worktree. When you finish, the worker commits them itself as the "
            "conflicting commit on HEAD, with that commit's message, trailers and author and your explanation "
            "appended, then replays the rest of the batch onto it with git; the queue runs CI on the whole batch. Do not commit, "
            "rebase, reset, cherry-pick or create branches: the worker reads only the working tree, and anything "
            "done to HEAD, the index, refs or history is discarded. There is nothing to push, and `gh` is not needed.",
            "",
            f"Do not introduce changes to {PROTECTED_PATHS}; a commit that itself modifies such a file keeps its change.",
        ]
    return [
        "",
        "## The result",
        "",
        f"The result is the commits in this worktree: a linear chain on `{base_short}` with one commit per PR in the same "
        "order as now, each squash commit keeping its `Source-PR:` and `Accepted-Head:` trailers and its subject ending "
        "in ` (#N)`. The queue reads the chain from here when you finish, validates it and runs CI itself, so there is "
        "nothing to push, publish or report anywhere else, and `gh` is not needed. Leave HEAD (detached) at the chain "
        "tip with a clean working tree.",
        "",
        f"Do not introduce changes to {PROTECTED_PATHS}; a constituent commit that itself modifies such a file keeps "
        "its change.",
    ]


def _autosquash(base_short: str) -> str:
    return f"`GIT_EDITOR=true GIT_SEQUENCE_EDITOR=: git rebase -i --autosquash --keep-empty --empty=keep {base_short}`"


def _editing_section(context: PromptContext, chain: list[ChainCommit], base_short: str, where: str | None) -> list[str]:
    if resolving(context):
        return [
            "",
            "## Resolving the commit",
            "",
            "Edit the conflicting files so they hold this commit's change on top of HEAD, with every conflict "
            "marker removed: keep the pull request's mathematics and what the target changed. Edit other files "
            "too when the resolution needs it (an import, or a name the target changed). When the change is "
            "already entirely on the target, make the files match HEAD: the commit becomes an empty one, never "
            "a dropped one.",
            "",
            f"Then write a very concise explanation of what you changed and why to `{LISTINGS_DIR}/{EXPLANATION_FILE}` "
            "(ignored by Git); the worker appends it to the commit's message.",
        ]
    source = f" (the owning commit's SHA is in the evidence above{' and in `' + where + '`' if where else ''})"
    return [
        "",
        "## Editing constituent commits",
        "",
        "Edit the commit that owns the change rather than adding a repair commit on top: make the fix in the working "
        f"tree, `git add` it, `git commit --fixup=<sha>`{source}, and append your explanation to that commit's message "
        'with `git commit --allow-empty --squash=<sha> -m "<explanation>"`; then '
        + _autosquash(base_short)
        + " folds them into the chain, keeping each commit's message and author and adding the explanation after the "
        "trailers. A contribution reduced to nothing stays as an empty commit, never a dropped one.",
    ]


def _review_size_section(check_command: str | None) -> list[str]:
    """What a `policy` finding (staging's member review-size policy) asks of the repair."""
    ci_git = diff_guard.ci_git
    # TauCetiTools split the shared line cap into added and removed caps; read either layout so
    # this prompt works against TauCetiTools on both sides of that change.
    added_cap = getattr(ci_git, "REVIEW_ADDED_LINE_CAP", None) or ci_git.REVIEW_LINE_CAP
    removed_cap = getattr(ci_git, "REVIEW_REMOVED_LINE_CAP", None) or ci_git.REVIEW_LINE_CAP
    lines = [
        "## The review-size policy",
        "",
        "The `policy` findings above are staging's member review-size policy, not a build error. It measures each "
        "member's commit as it sits in this chain against that commit's parent, that is the diff that lands for "
        f"the member, with PR CI's caps: a new Lean file at most {ci_git.NEW_FILE_LINE_CAP} lines, and at most "
        f"{added_cap} added lines, {removed_cap} removed lines and {ci_git.REVIEW_FILE_CAP} "
        "files per member (Lake-pin bumps are exempt from the line caps; a member whose listing says "
        "`large_refactor` carries a repository admin's label and is exempt from all three).",
        "",
        "Splitting the change inside the batch is a valid repair: for example split a too-long new file into two "
        "or more smaller files (each importing what it needs, with its importers updated), keeping the result in "
        "that member's own commit and explaining the split in its message. Do not move the content into another "
        "member's commit. A member that cannot be brought within the caps without changing its mathematics may be "
        "left out instead, as described below.",
        "",
    ]
    if check_command:
        lines += [
            f"`{check_command}` runs this policy on every commit against its parent after its chain checks; it must "
            f"print `ok`. `{check_command} --size <commit>` prints one commit's measured sizes and violations "
            "against its parent as JSON, while you work.",
            "",
        ]
    return lines


def compose_prompt(context: PromptContext, findings: dict, chain: list[ChainCommit], clone: Path) -> str:
    """The plan's instruction, then what happened, the evidence with git refs, the result the queue
    expects, the editing instruction and the local verification.

    With a ``listings_path`` the member listings go to ``.tauceti-repair/members.jsonl`` in the
    worktree and the check script beside it (``write_listings``); without one (the experiment's
    prompt preview) the listings are inline. ``artifacts_cold`` changes the verification advice from
    an incremental whole-library build to building the touched modules first.
    """
    base_short = context.base[:12]
    lines = [RESOLUTION_INSTRUCTION if resolving(context) else context.instruction or AGENT_INSTRUCTION, ""]
    conflict = context.conflict if context.kind in REBASE_KINDS else None
    landed = landed_on_main(context, chain, clone)
    where = write_listings(context, chain, landed) if context.listings_path is not None else None
    knowledge = findings.get("admission_predictions")
    if knowledge and context.listings_path is not None:
        (context.listings_path.parent / "admission.json").write_text(json.dumps(knowledge, indent=2) + "\n")
    check_command = f"python3 {LISTINGS_DIR}/{CHECK_FILE}" if where and not resolving(context) else None
    if conflict:
        happened, evidence = _rebase_sections(context, chain, clone, base_short, where)
        lines += happened + evidence
    elif knowledge and knowledge.get("proactive"):
        lines += [
            "## What happened",
            "",
            f"This batch of {len(chain)} attributed PR commits is on `{base_short}`. Its first CI attempt is still "
            "being validated. Compiled accepted-input records predict an interaction worth checking now; no failed "
            "CI verdict is implied. Resolve real problems found by the worker's scripted build and audits. If those "
            "checks pass and no edit is needed, leave the chain unchanged; the controller keeps its existing CI.",
            "",
            "## Admission and build evidence",
            "",
        ]
    elif context.scope_failure_only:
        lines += [
            "## What happened",
            "",
            f"This batch of {len(chain)} attributed PR commits on `{base_short}` passed compilation, but its "
            "scope-policy verdict failed. This is not a failed Lean build. Inspect the recorded policy finding; "
            "the necessary correction may be in trusted tooling outside this candidate. If no source edit is "
            "needed, leave the valid chain clean and unchanged. The worker may submit that same tip for fresh "
            "normal CI; no check is waived. Do not manufacture an edit or remove human-owned contributions.",
            "",
            "## CI policy evidence",
            "",
        ]
    elif context.kind == "prepare" and context.pre_rebased:
        lines += [
            "## What happened",
            "",
            f"This batch of {len(chain)} squash commits, one per pull request, is waiting behind the queue's head and "
            f"has been replayed onto the head's tip `{base_short}`, the commit it becomes the next head on when the "
            "head lands as it is. Fix what fails to build on that tip so the batch is ready when it becomes the head; "
            "nothing you do is a verdict. The head's CI round decides later, and your edits travel with the members."
            + (f" {context.origin}" if context.origin else "")
            + f" Your job is to make the whole batch build on `{base_short}`; the head's own commits below it are not "
            "yours to edit.",
            "",
            f"You are in a private, detached Git worktree of {context.repository}; HEAD is the batch's pre-rebased tip "
            f"on `{base_short}`.",
            "",
            "## Build evidence",
            "",
            "No CI run has seen this chain. The worker's own whole-library `lake build --iofail` of it reports the "
            "errors; see the build section below.",
            "",
        ]
    elif context.kind == "prepare":
        lines += [
            "## What happened",
            "",
            f"This batch of {len(chain)} squash commits, one per pull request, is waiting behind the queue's head on "
            f"the `main` commit `{base_short}`. This batch has not yet been tried; fix what fails to build so it is "
            "ready when it becomes the head; nothing you do is a verdict. The head's CI round decides later, after "
            "the batch is rebased onto the `main` of that time, and your edits travel with its members."
            + (f" {context.origin}" if context.origin else "")
            + f" Your job is to make the whole batch build on `{base_short}`.",
            "",
            f"You are in a private, detached Git worktree of {context.repository}; HEAD is the batch's tip on "
            f"`{base_short}`.",
            "",
            "## Build evidence",
            "",
            "No CI run has seen this batch. The worker's own whole-library `lake build --iofail` of it reports the "
            "errors; see the build section below.",
            "",
        ]
    else:
        lines += [
            "## What happened",
            "",
            f"The queue built this batch of {len(chain)} squash commits, one per pull request, on the `main` commit "
            f"`{base_short}` with CI (`lake build --iofail`, as the staging build runs it) and the build failed."
            + (f" {context.origin}" if context.origin else "")
            + f" Your job is to make the whole batch build on `{base_short}`.",
            "",
            f"You are in a private, detached Git worktree of {context.repository}; HEAD is the batch's tip on "
            f"`{base_short}`.",
            "",
            "## CI failure evidence",
            "",
            "The staging build ran `lake build --iofail` with `--fail-fast`, so it reports the first independently broken "
            "module; more may appear once that one builds. Audit and lint phases only run after a complete build.",
            "",
        ]
    if findings["compiler_errors"]:
        lines.append("Compiler errors:")
        lines.append("")
        for error in findings["compiler_errors"]:
            if error.get("path"):
                lines.append(compiler_error_line(clone, chain, error))
            else:
                lines.append("- Build/verification diagnostic (no file path):")
            for text in str(error.get("message", "")).splitlines():
                lines.append(f"      {text}")
        lines.append("")
    if findings["failed_modules"] and not findings["compiler_errors"]:
        lines.append("Modules CI failed to build: " + ", ".join(f"`{m}`" for m in findings["failed_modules"]) + ".")
        lines.append("")
    lines += audit_finding_lines(findings, chain, clone)
    if findings["lint"]["findings"] or findings["lint"]["report"]:
        lines.append("Lint findings (new violations against the grandfathered baselines; CI runs these lints):")
        lines.append("")
        lines += lint_finding_lines(findings["lint"]["findings"], chain, clone)
        if findings["lint"]["report"]:
            lines.append("")
            lines.append("Lint report excerpt:")
            lines.append("")
            lines += [f"    {text}" for text in findings["lint"]["report"][:40]]
        lines.append("")
    if findings.get("other"):
        lines.append("Other CI findings:")
        lines.append("")
        for finding in findings["other"]:
            owners = owners_of(clone, chain, finding["module"]) if finding.get("module") else []
            where_text = f" in `{finding['module']}` ({_owner_text(owners, chain)})" if finding.get("module") else ""
            lines.append(f"- {finding['kind']}{where_text}: {finding['message']}")
        lines.append("")
        if any(finding.get("kind") == "policy" for finding in findings["other"]):
            lines += _review_size_section(check_command)
    if context.named_modules:
        lines.append(
            "Modules the journal's diagnostics name: " + ", ".join(f"`{m}`" for m in context.named_modules) + "."
        )
    if context.suspects:
        lines.append(
            "Bors attributed the failure to PR "
            + ", ".join(f"#{p} (accepted head `{context.suspect_heads.get(p, '?')[:12]}`)" for p in context.suspects)
            + "; use this as a hint, not a verdict."
        )
    if not conflict and where:
        lines.append(
            f"Every member with its `position`, `commit`, `pr`, `title`, `accepted_head` and `provenance` is in "
            f"`{where}`, one JSON object per line, in chain order; `grep` it for a PR number or commit (ignored by Git)."
        )
    if context.feedback:
        lines += [
            "",
            "## A previous attempt was rejected",
            "",
            "The queue did not adopt the chain a previous attempt of this task returned. Its validation report:",
            "",
            *[f"    {text}" for text in context.feedback.splitlines()],
            "",
            "Start from the working tree as it is now and resolve what these checks report."
            if resolving(context)
            else "Start from HEAD as it is now and produce a chain that passes these checks.",
        ]
    if where is None:
        lines += _inline_listing(context, chain, landed)
    lines += _no_repair_section(context, chain)
    if context.repair_context is not None and where:
        lines += context.repair_context.prompt_lines()
    if context.kind == "pre_rebase":
        from tauceti_queue.repair_context import cross_batch_lines  # repair_context imports this module

        lines += cross_batch_lines(findings.get("cross_batch"))
        lines += prepare_errors_lines(findings.get("prepare_errors"))
    from .admission_planning import prompt_lines

    lines += prompt_lines(knowledge, with_file=context.listings_path is not None)
    lines += _result_section(context, base_short)
    lines += _editing_section(context, chain, base_short, where)
    lines += _verification_section(context, findings, base_short, check_command)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines))


PREPARE_ERRORS_SHOWN = 20


def prepare_errors_lines(record: dict | None) -> list[str]:
    """The prompt's section for a pre-rebase of a prepared batch: the errors its preparation's build
    reported that no later worker build showed fixed; empty when there were none."""
    errors = [e for e in (record or {}).get("errors") or [] if isinstance(e, dict)]
    if not errors:
        return []
    lines = [
        "",
        "## Errors the batch's preparation left",
        "",
        f"Before this task the batch was built and repaired on its own base (prepare task {record.get('task_id')}). "
        "Its build reported these errors, which no later worker build showed fixed. Check them once the chain is on "
        "the head's tip and fix those that remain in the member that owns the file:",
        "",
    ]
    for error in errors[:PREPARE_ERRORS_SHOWN]:
        where = f"{error.get('path') or error.get('file') or '?'}:{error.get('line', 0)}:{error.get('column', 0)}"
        message = str(error.get("message") or "").strip().splitlines()
        lines.append(f"- `{where}`" + (f": {message[0]}" if message else ""))
    omitted = len(errors) - PREPARE_ERRORS_SHOWN + int(record.get("omitted") or 0)
    if omitted > 0:
        lines.append(f"- and {omitted} more in the task's `prepare_errors` diagnostics")
    return lines


def resolution_explanation_prompt(source_pr: str) -> str:
    """Ask for the missing explanation of a conflict resolution."""
    return (
        f"Your resolution of {source_pr}'s commit is in the working tree, but `{LISTINGS_DIR}/{EXPLANATION_FILE}` is "
        "missing or empty. Write a very concise explanation of what you changed to resolve the conflict and why to "
        "that file. Change nothing else, then stop."
    )


def lint_finding_lines(found: list[dict], chain: list[ChainCommit], clone: Path) -> list[str]:
    """One line per lint finding: the linter, the declaration and the file with the member that owns it."""
    lines = []
    for finding in found:
        path = finding.get("path") or (
            declaration_module(finding["declaration"]) if finding.get("declaration") else None
        )
        owners = owners_of(clone, chain, path) if path else []
        where_text = f" in `{path}` ({_owner_text(owners, chain)})" if path else ""
        lines.append(f"- linter `{finding.get('linter')}`: `{finding.get('declaration')}`{where_text}")
    return lines


def audit_finding_lines(findings: dict, chain: list[ChainCommit], clone: Path) -> list[str]:
    """The duplicate-declaration and import-collision findings, with the members that own their modules."""
    lines = []
    if findings["duplicate_declarations"]:
        lines.append("Audit findings (duplicate declarations across modules; the audit rejects a name declared twice):")
        lines.append("")
        for duplicate in findings["duplicate_declarations"]:
            modules = [module_to_path(m) for m in duplicate["modules"]]
            lines.append(
                f"- `{duplicate['declaration']}` is declared in both "
                + " and ".join(f"`{m}` ({_owner_text(owners_of(clone, chain, m), chain)})" for m in modules)
            )
        lines.append("")
    if findings["import_collisions"]:
        lines.append("Audit findings (import collisions):")
        lines.append("")
        for collision in findings["import_collisions"]:
            module, other = module_to_path(collision["module"]), module_to_path(collision["other_module"])
            lines.append(
                f"- importing `{module}` ({_owner_text(owners_of(clone, chain, module), chain)}) "
                f"failed: the environment already contains `{collision['declaration']}` from `{other}` "
                f"({_owner_text(owners_of(clone, chain, other), chain)})"
            )
        lines.append("")
    return lines


# Seconds one Lean elaboration the agent runs itself may take in a fix turn after the chain builds
# (``repair_task.RunnerConfig.fix_lean_limit``, ``repair_agent_tools.LEAN_LIMIT_VARIABLE``).
FIX_LEAN_LIMIT_SECONDS = 600


def fix_lean_limit_note(seconds: float) -> str:
    """What a fix turn after a passing build tells the agent about its Lean command limit."""
    return (
        "The chain already builds, and the worker reruns the whole-library build, lint and audit when you "
        f"return, so this turn needs no whole-library check of your own. Each `lean`, `lake env` or `lake lean` "
        f"you run here is stopped after {seconds / 60:g} minutes: do not import the whole library, build it, or "
        "elaborate with `maxHeartbeats 0` to find a slow term. Use "
        f"`{LISTINGS_DIR}/check-findings` (not limited) to recheck the findings and the modules you edit, keep "
        "scratch files to the modules involved with a bounded `set_option maxHeartbeats`, and return when they "
        "pass; the worker's lint is the whole-library check."
    )


def early_lint_prompt(
    findings: dict,
    chain: list[ChainCommit],
    clone: Path,
    *,
    base: str,
    whole_library: bool = False,
    lean_limit: float | None = None,
) -> str:
    """The follow-up turn, in the agent's own session, with the early checks' findings
    (`repair_audit.early_lint`): the chain builds, but the environment lint over the changed modules and
    their neighbours (with the whole library imported when ``whole_library``), the whole-library
    duplicate-declaration check, or the style and dot-notation lints on the changed files, reports these,
    so the worker's full verification would fail on them.
    ``lean_limit`` adds ``fix_lean_limit_note``: the turn's limit on each Lean command the agent runs."""
    lint = findings["lint"]["findings"] or findings["lint"]["report"]
    audit = audit_finding_lines(findings, chain, clone)
    imported = ", with the whole library imported as in staging's lint," if whole_library else ","
    lines = [
        "The worker built the whole library from your chain, and it builds. Before its full verification, it ran "
        "quick checks: staging's environment lint (`#lint`) on the modules this chain changes and the "
        f"unchanged modules with simp lemmas that those adding simp lemmas import{imported} and the audit's "
        "duplicate-declaration check over the whole library, and also the style and dot-notation lints on the files "
        "this chain changes, including your own edits since the session started. They report these findings:",
        "",
    ]
    if lint:
        lines += ["Lint findings:", "", *lint_finding_lines(findings["lint"]["findings"], chain, clone)]
        if findings["lint"]["report"]:
            lines += ["", "Lint report excerpt:", "", *[f"    {text}" for text in findings["lint"]["report"][:40]]]
        lines.append("")
    lines += audit
    lines += [
        "They compile, so no build showed them. A style finding (such as a line over 100 characters) or a "
        "dot-notation finding is usually in a line just edited; fix it at the reported line (`check-findings` "
        "does not rerun those two lints, the full verification does). The environment lint and "
        "duplicate findings usually come from two members together: a "
        "`simpNF` finding often means one member's new `@[simp]` lemma now rewrites another simp lemma (its "
        "left-hand side is no longer in simp normal form, or `simp` proves it from the other lemma), and a "
        "duplicate declaration means two members declare the same name in different modules, which only "
        "collides when the whole library is imported together. Fix each one in the commit of the member that "
        "owns the reported declaration, or in the member that caused it when that is the better fix (for a "
        "duplicate, keep one canonical declaration and import its module where the other was, or rename one), "
        "with the same rules as before: keep every constituent commit, its message as a prefix and its "
        "trailers, and append a concise explanation to each message whose content you change. They are also "
        f"appended to `{LISTINGS_DIR}/errors.jsonl`, and `{LISTINGS_DIR}/check-findings` now runs these checks "
        "on their modules and the modules you edit.",
        "",
        "A lint finding that says `LINTER FAILED` with a `(deterministic) timeout` (for example at `typeclass` "
        "or `whnf`) can depend on what else is imported: with the whole library loaded there are more instances "
        "and simp lemmas to try. `check-findings` imports only the modules it lints, so its pass does not show "
        "that the whole-library lint accepts such a declaration; remove the cause (the costly instance search, "
        "unfolding or simp set) rather than relying on that pass.",
        "",
        *([fix_lean_limit_note(lean_limit), ""] if lean_limit else []),
        f"Then return your summary, with HEAD (detached) at the chain tip, still a linear chain on `{base[:12]}`, "
        "and a clean working tree. The worker runs its full verification next, the whole-library lint included.",
    ]
    return "\n".join(lines)


def explanation_prompt(unexplained: list[str], chain: list[ChainCommit], *, base: str | None = None) -> str:
    """Ask for missing explanations using the current result's commits and target base."""
    by_pr = {c.pr: c for c in chain if c.pr is not None}
    lines = [
        "The chain at HEAD changes the content of these constituent commits without appending an explanation to "
        "their messages:",
        "",
    ]
    for source_pr in unexplained:
        number = pr_number(source_pr)
        commit = by_pr.get(number)
        lines.append(f"- {source_pr}" + (f": `{commit.sha[:12]}` {commit.subject}" if commit else ""))
    lines += [
        "",
        "Append a very concise explanation of what changed and why to each of these messages, preserving the existing "
        "message text as a prefix and keeping the `Source-PR:` and `Accepted-Head:` trailers. Change nothing else: no "
        "content edits, no reordering, no new commits. Leave HEAD (detached) at the reworded chain tip, still a linear "
        f"chain on `{(base[:12] if base else chain[0].parent[:12] if chain else '?')}`, "
        "with a clean working tree, then stop.",
    ]
    return "\n".join(lines)


# ----------------------------------------------------------------------------------------------
# Agent


def claude_profile():
    from tauceti_worker.agents import resolve_authoring_profile

    return resolve_authoring_profile("claude")


def codex_profile():
    from tauceti_worker.agents import resolve_authoring_profile

    return resolve_authoring_profile("codex")


# The repair agent's provider, as the task's provider chain names it: the Claude subscription, the Codex
# subscription, or Claude billed to the API through ``ANTHROPIC_API_KEY``.
PROVIDERS = ("claude", "codex", "api")


def prepare_claude_config(root: Path, *, credentials: bool = True) -> Path:
    """An isolated Claude config dir seeded the way workers seed theirs: credentials, not personality.

    With ``credentials=False`` (the ``api`` provider) the dir is a separate one that holds no
    subscription credential at all, so ``claude`` can only authenticate with the API key in its
    environment and the subscription is never billed by accident."""
    from tauceti_worker.agents import seed_worker_claude_config
    from tauceti_worker.quota import claude_dir

    iso = root / ("claude-config" if credentials else "claude-config-api")
    iso.mkdir(parents=True, exist_ok=True)
    real = claude_dir(Path(os.environ.get("HOME", os.path.expanduser("~"))))
    seed_worker_claude_config(real, iso)
    for name in (".credentials.json",):
        src = real / name
        if credentials and src.exists():
            shutil.copy2(src, iso / name)
        elif not credentials:
            (iso / name).unlink(missing_ok=True)
    return iso


def prepare_codex_home(root: Path) -> Path:
    """An isolated ``CODEX_HOME`` holding only the operator's Codex credential (``auth.json``), copied
    from the real one (``$CODEX_HOME``, default ``~/.codex``) the way ``agents.isolate_home`` seeds a
    worker's: no host ``config.toml`` (the model and effort come from the authoring profile's flags)."""
    from tauceti_worker.quota import codex_dir

    iso = root / "codex-home"
    iso.mkdir(parents=True, exist_ok=True)
    real = codex_dir(Path(os.environ.get("HOME", os.path.expanduser("~"))))
    src = real / "auth.json"
    if src.exists():
        shutil.copy2(src, iso / "auth.json")
    return iso


def prepare_claude_shell_env(config: Path, guard: Path | None = None) -> Path:
    """Keep unattended Bash stdin at EOF, including commands with heredocs, and source ``guard``
    (``repair_agent_tools``' shell guard): Claude Code's Bash sources this file, not ``BASH_ENV``.

    Claude's native guard misses compound commands: anthropics/claude-code#84424.
    The CLI re-reads this file after cwd changes, so keep it in persistent config,
    and replace atomically because parallel repair agents share that config.
    """
    path = config.resolve() / "bash-env.sh"
    fd, name = tempfile.mkstemp(prefix=".bash-env-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write("exec </dev/null\n")
            if guard is not None:
                stream.write(f". {shlex.quote(str(guard))}\n")
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
    return path


def isolation_env(
    root: Path, env_lake: dict | None = None, provider: str = "claude", *, api_key: str | None = None
) -> dict:
    """Environment changes that keep a repair agent private: no GitHub credentials, no push, its
    own provider config dir with that provider's credential and no other, and the private artifact
    pool. ``provider`` is one of ``PROVIDERS``; the ``api`` provider gets ``api_key`` as
    ``ANTHROPIC_API_KEY`` and ``TAUCETI_CLAUDE_BILLING=api``, the subscription providers get neither."""
    if provider not in PROVIDERS:
        raise ValueError(f"unknown repair provider {provider!r} (one of {', '.join(PROVIDERS)})")
    changes: dict = {}
    for key in LAKE_ENV_KEYS:
        if env_lake and key in env_lake:
            changes[key] = env_lake[key]
    # The agent's lake, lean and elan run in the build sandbox (repair_agent_tools), which also hides
    # the worker's credential paths named here; the agent's own environment loses their variables.
    from tauceti_queue import repair_agent_tools, repair_sandbox

    changes[repair_sandbox.HIDDEN_VARIABLE] = os.pathsep.join(str(p) for p in repair_sandbox.credential_paths())
    # The worker's Lean job cap, so the agent's builds take the same one (0: uncapped), or this task's
    # narrower share of the host-wide budget (``repair_lean_budget.agent_jobs``).
    from tauceti_queue import repair_lean_budget

    changes[repair_sandbox.LEAN_JOBS_VARIABLE] = str(repair_lean_budget.agent_jobs(repair_sandbox.lean_jobs()) or 0)
    changes.update(repair_agent_tools.agent_environment(root))
    changes["OPENAI_API_KEY"] = None
    if provider == "api":
        changes["CLAUDE_CONFIG_DIR"] = str(prepare_claude_config(root, credentials=False))
        changes["ANTHROPIC_API_KEY"] = api_key
        changes["TAUCETI_CLAUDE_BILLING"] = "api"
    else:
        changes["ANTHROPIC_API_KEY"] = None
        changes["TAUCETI_CLAUDE_BILLING"] = None
        if provider == "codex":
            changes["CODEX_HOME"] = str(prepare_codex_home(root))
        else:
            changes["CLAUDE_CONFIG_DIR"] = str(prepare_claude_config(root))
    if provider != "codex":
        # The host launcher supplies this through --settings, above project/user
        # settings and inherited CLAUDE_ENV_FILE; this private queue config owns it.
        changes["TAUCETI_REPAIR_CLAUDE_ENV_FILE"] = str(
            prepare_claude_shell_env(Path(changes["CLAUDE_CONFIG_DIR"]), Path(changes["BASH_ENV"]))
        )
    changes["GH_TOKEN"] = None
    changes["GITHUB_TOKEN"] = None
    changes["TAUCETI_QUEUE_TOKEN"] = None
    changes["TAUCETI_QUEUE_TOKEN_FILE"] = None
    changes["TAUCETI_QUEUE_GITHUB_APP"] = None
    changes["TAUCETI_QUEUE_CONFIG"] = None
    empty_gh = root / "gh-config-empty"
    empty_gh.mkdir(parents=True, exist_ok=True)
    changes["GH_CONFIG_DIR"] = str(empty_gh)
    changes["GIT_CONFIG_COUNT"] = "2"
    changes["GIT_CONFIG_KEY_0"] = "remote.origin.pushurl"
    changes["GIT_CONFIG_VALUE_0"] = str(root / "no-push")
    changes["GIT_CONFIG_KEY_1"] = "advice.detachedHead"
    changes["GIT_CONFIG_VALUE_1"] = "false"
    return changes


def agent_environment(
    prompt: str, root: Path, env_lake: dict, deadline_seconds: float
) -> tuple[list[str], dict, str | None]:
    """The worker's exact argv for a Claude host round, plus the experiment's isolation, plus the text
    for the agent's stdin: the prompt when it is too long for argv (``agents.PROMPT_ARGV_LIMIT``), else
    None because the prompt is in argv."""
    os.environ["TAUCETI_ROUND_DEADLINE"] = str(time.time() + deadline_seconds)
    from tauceti_worker.agents import host_agent_launch
    from tauceti_worker.config import environment

    # The prompt states SHELL_LIMIT_SECONDS and COMMAND_LIMIT_SECONDS; the launch must grant them.
    with environment(
        **isolation_env(root, env_lake),
        TAUCETI_SHELL_LIMIT_SECONDS=str(SHELL_LIMIT_SECONDS),
        **{repair_agent_tools.COMMAND_LIMIT_VARIABLE: str(COMMAND_LIMIT_SECONDS)},
    ):
        argv, env, stdin_text = host_agent_launch(prompt, claude_profile())
    return argv, env, stdin_text


def run_agent(
    worktree: Path, argv: list[str], env: dict, logdir: Path, timeout: float, stdin_text: str | None = None
) -> dict:
    """Run the agent with its stream-json transcript captured; wall time from handoff to exit.

    ``stdin_text`` is written to the agent's stdin and then closed (a prompt too long for argv); without
    it stdin is closed at once. A process that cannot be created at all (``OSError`` from ``Popen``: a
    missing executable, an argv the kernel rejects) is reported as ``"outcome": "agent_launch_failed"``
    with ``rc`` None, rather than raised, so the record names the launch as the cause.
    """
    logdir.mkdir(parents=True, exist_ok=True)
    stream = logdir / "agent-stream.jsonl"
    stderr = logdir / "agent-stderr.log"
    before = host_state(worktree)
    started = time.monotonic()
    timed_out = False
    launch_error = None
    with stream.open("wb") as out, stderr.open("wb") as err:
        stdin = subprocess.DEVNULL if stdin_text is None else subprocess.PIPE
        try:
            proc = subprocess.Popen(
                argv, cwd=worktree, env=env, stdin=stdin, stdout=out, stderr=err, start_new_session=True
            )
        except OSError as error:
            launch_error = f"{type(error).__name__}: {error}"
            err.write(f"agent process could not start: {launch_error}\n".encode())
            rc = None
        else:
            try:
                # communicate() writes the whole prompt and closes stdin; stdout/stderr are files, so
                # nothing here waits on the agent's output.
                proc.communicate(input=None if stdin_text is None else stdin_text.encode(), timeout=timeout)
                rc = proc.returncode
            except subprocess.TimeoutExpired:
                timed_out = True
                os.killpg(proc.pid, 15)
                try:
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, 9)
                    proc.wait()
                rc = 124
    record = {
        "rc": rc,
        "outcome": "agent_launch_failed" if launch_error else ("timed_out" if timed_out else "exited"),
        "launch_error": launch_error,
        "prompt_via": "argv" if stdin_text is None else "stdin",
        "timed_out": timed_out,
        "wall_seconds": round(time.monotonic() - started, 1),
        "stream": str(stream),
        "load_before": before,
        "load_after": host_state(worktree),
    }
    record.update(agent_usage(stream, Path(env.get("CLAUDE_CONFIG_DIR", ""))))
    return record


def price_usage(provider: str, model: str | None, usage: dict) -> float | None:
    """Estimated API cost of one session's token totals from the repository's dated price table."""
    from tauceti_worker.cost_model import _api_cost

    tokens = {k: int(v) for k, v in (usage or {}).items() if isinstance(v, (int, float))}
    if not tokens:
        return None
    value = _api_cost(provider, model, tokens, dt.datetime.now(dt.UTC))
    return round(value, 4) if value is not None else None


def agent_usage(stream: Path, config_dir: Path | None = None) -> dict:
    """Tokens, model and estimated API cost from the stream-json transcript.

    Assistant events repeat the message usage per content block, so usage is counted once per message
    id (as ``cost_model._parse_claude`` does). Cost uses the repository's dated price table through
    ``cost_model._api_cost``; Claude's own ``total_cost_usd`` is kept beside it for comparison.
    """
    from tauceti_worker.cost_model import _api_cost

    totals: collections.defaultdict[str, int] = collections.defaultdict(int)
    per_model: dict[str, collections.defaultdict[str, int]] = {}
    seen: set[str] = set()
    model = None
    result_event: dict = {}
    session_id = None
    if stream.exists():
        with stream.open(errors="replace") as handle:
            for line in handle:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                session_id = event.get("session_id") or session_id
                if event.get("type") == "assistant":
                    message = event.get("message") or {}
                    usage = message.get("usage") or {}
                    this_model = message.get("model")
                    if isinstance(this_model, str) and this_model != "<synthetic>":
                        model = this_model
                    usage_id = str(message.get("id") or event.get("uuid"))
                    if usage and usage_id not in seen:
                        seen.add(usage_id)
                        bucket = per_model.setdefault(str(this_model), collections.defaultdict(int))
                        for key, value in usage.items():
                            if isinstance(value, (int, float)):
                                totals[key] += int(value)
                                bucket[key] += int(value)
                        creation = usage.get("cache_creation") or {}
                        if isinstance(creation, dict):
                            for suffix, key in (
                                ("1h", "ephemeral_1h_input_tokens"),
                                ("5m", "ephemeral_5m_input_tokens"),
                            ):
                                value = creation.get(key)
                                if isinstance(value, (int, float)):
                                    totals[f"cache_creation_{suffix}_input_tokens"] += int(value)
                                    bucket[f"cache_creation_{suffix}_input_tokens"] += int(value)
                elif event.get("type") == "result":
                    result_event = event
    # The result event's per-model totals are authoritative: assistant events report a message's usage
    # as it streams, so the output count of the first event per message id is a lower bound.
    reported = result_event.get("modelUsage") or {}
    if isinstance(reported, dict) and reported:
        per_model = {}
        totals = collections.defaultdict(int)
        for name, usage in reported.items():
            if not isinstance(usage, dict):
                continue
            bucket = collections.defaultdict(int)
            for source, key in (
                ("inputTokens", "input_tokens"),
                ("outputTokens", "output_tokens"),
                ("cacheReadInputTokens", "cache_read_input_tokens"),
                ("cacheCreationInputTokens", "cache_creation_input_tokens"),
                ("cacheCreationEphemeral5mInputTokens", "cache_creation_5m_input_tokens"),
                ("cacheCreationEphemeral1hInputTokens", "cache_creation_1h_input_tokens"),
            ):
                value = usage.get(source)
                if isinstance(value, (int, float)):
                    bucket[key] += int(value)
                    totals[key] += int(value)
            per_model[name] = bucket
            model = model or name
    when = dt.datetime.now(dt.UTC)
    cost = 0.0
    priced = True
    for name, bucket in per_model.items():
        value = _api_cost("claude", name, dict(bucket), when)
        if value is None:
            priced = False
        else:
            cost += value
    tokens = {
        key: totals.get(key, 0)
        for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
    }
    tokens["total_tokens"] = sum(tokens.values())
    return {
        "model": model,
        "session_id": session_id,
        "tokens": tokens,
        "models": {name: dict(bucket) for name, bucket in per_model.items()},
        "estimated_cost_usd": round(cost, 4) if priced else None,
        "claude_reported_cost_usd": result_event.get("total_cost_usd"),
        "num_turns": result_event.get("num_turns"),
        "result_subtype": result_event.get("subtype"),
        "is_error": result_event.get("is_error"),
        "final_text": (result_event.get("result") or "")[:4000]
        if isinstance(result_event.get("result"), str)
        else None,
    }


def write_record(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(public(record), indent=1, default=str))
    os.replace(tmp, path)
