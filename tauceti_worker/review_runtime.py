"""Resolve one review engine for preparation, inference, publication and archive.

The source shim already supplies Tools. The review engine is Python source, so
the existing on-demand checkout works in both a shim and an installed Worker;
neither needs another distribution/pin in the launcher's inline dependencies.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .config import NoProgress
from .runtime_status import report_runtime, runtime_snapshot

# Runtime status fields for saved review recovery. Recovery runs before provider admission and the
# round then selects unrelated work whatever the outcome, so these are the only sign of a stuck review.
# BLOCKED: retained output needs its original publisher or a record repair, which only an operator gives.
# RETRY: a publisher failed, was interrupted or exited without confirmation; the next round retries.
RECOVERY_BLOCKED = "review_recovery_blocked"
RECOVERY_RETRY = "review_recovery_retry"
_raised: set[str] = set()


class RecoveryWithheld(NoProgress):
    """Recovery visited every eligible workspace and some output stays retained.

    Other NoProgress from ``recover`` (an engine that could not be prepared, an App token that could
    not be minted) means recovery did not run, so it proves nothing about the status fields.
    """


def _raise_recovery(field: str) -> None:
    # Report at once, before another publisher can fail or the round is killed. Never include
    # identities, PR numbers or retained output in the runtime signal.
    _raised.add(field)
    report_runtime(**{field: True})


def settle_recovery_status(*, complete: bool) -> None:
    """End a round's recovery: when it ran completely, clear the fields it did not raise.

    A warning set by an earlier round therefore stays visible, through any unrelated work, until a
    later round's recovery runs to the end without raising it again.
    """
    if complete:
        fields = {field: field in _raised for field in (RECOVERY_BLOCKED, RECOVERY_RETRY)}
        current = runtime_snapshot()
        # Most rounds change nothing; skip the write and its activity refresh then.
        if any(current.get(field, False) is not value for field, value in fields.items()):
            report_runtime(**fields)
    _raised.clear()


@dataclass(frozen=True)
class ReviewRuntime:
    directory: Path
    revision: str

    def command(self, *arguments):
        return [
            sys.executable,
            str(self.directory / "runner/cli.py"),
            "--repo-dir",
            str(self.directory),
            *map(str, arguments),
        ]


def engine_directory(cfg) -> Path:
    """Where `resolve` keeps the review engine checkout; nothing is fetched or checked here."""
    override = os.environ.get("TAUCETI_REVIEW_ENGINE_DIR")
    if override:
        return Path(override).resolve()
    revision = os.environ.get("TAUCETI_REVIEW_REF")
    return cfg.state / "refs" / ("review-engine" + ("-" + revision if revision else ""))


def resolve(cfg):
    from .agents import fetch_ref
    from .constants import REVIEW
    from .worker_sources import shared_github_environment

    override = os.environ.get("TAUCETI_REVIEW_ENGINE_DIR")
    revision = os.environ.get("TAUCETI_REVIEW_REF")
    if revision and not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise NoProgress("review engine revision must be an exact configured commit")
    directory = engine_directory(cfg)
    if not override:
        with shared_github_environment(required=False):
            if revision:
                directory.mkdir(parents=True, exist_ok=True)
                commands = (
                    ["git", "init", "-q", str(directory)],
                    [
                        "git",
                        "-C",
                        str(directory),
                        "fetch",
                        "--no-tags",
                        "--depth=1",
                        f"https://github.com/{REVIEW}",
                        revision,
                    ],
                    ["git", "-C", str(directory), "checkout", "--detach", revision],
                )
                current = subprocess.run(
                    ["git", "-C", str(directory), "rev-parse", "HEAD"], capture_output=True, text=True
                )
                if current.returncode or current.stdout.strip() != revision:
                    for command in commands:
                        try:
                            result = subprocess.run(command, capture_output=True, timeout=300)
                        except (OSError, subprocess.TimeoutExpired) as error:
                            raise NoProgress(
                                f"review engine preparation unavailable ({type(error).__name__})"
                            ) from error
                        if result.returncode:
                            raise NoProgress("configured review engine could not be prepared")
            elif not fetch_ref(REVIEW, directory):
                raise NoProgress("review engine could not be prepared")
    if not (directory / "runner/cli.py").is_file() or not (directory / "rubrics").is_dir():
        raise NoProgress("review engine checkout is incomplete")
    current = subprocess.run(["git", "-C", str(directory), "rev-parse", "HEAD"], capture_output=True, text=True)
    return ReviewRuntime(directory, current.stdout.strip() if current.returncode == 0 else "")


def pending_reviews(cfg):
    """Withhold a selected head with paid output until common recovery reconciles it."""
    from .runtime_status import read_json

    pending = set()
    root = cfg.state / "review-work"
    if not root.is_dir():
        return pending
    for work in root.iterdir():
        if work.is_symlink() or not work.is_dir():
            continue
        receipt = read_json(work / "publication.json")
        context = read_json(work / "review-context.json")
        if receipt.get("state") == "prepared":
            pending.add((receipt.get("pr"), receipt.get("head")))
        elif not receipt and context and not context.get("complete"):
            for name in ("post_plan.json", "plan.json"):
                plan = work / name
                if plan.is_file() and read_json(plan).get("review_changed") is not False:
                    pending.add((context.get("pr"), context.get("head")))
    return pending


def recover(worker, *, numbers=()):
    """Reconcile paid output before provider admission, independently of the source."""
    import shutil

    from tauceti_tools.forge import GITHUB

    from . import live_use
    from .retention import locked, read_json

    root = worker.cfg.state / "review-work"
    if not root.is_dir():
        return False
    identity = getattr(worker.gh, "identity", None)
    expected = identity.record() if identity else dict(forge=dict(kind="github", url=GITHUB.url), name=worker.gh.repo)
    eligible, unreadable = [], False
    for work in sorted(root.iterdir()):
        if work.is_symlink() or not work.is_dir():
            continue
        try:
            with locked(work / "live.lock"), locked(work / "runner.lock"):
                context = read_json(work / "review-context.json")
                receipt = read_json(work / "publication.json")
                if (work / "publication.json").exists() and not receipt:
                    unreadable = True
                    continue
                record = receipt or context
                if not record:
                    continue
                if (
                    record.get("source") != expected
                    or Path(record.get("ledger", record.get("store", ""))).resolve() != worker.cfg.store.resolve()
                ):
                    from .config import log

                    log(f"review recovery: preserving {work.name}, which belongs to another source/store")
                    continue
                if numbers and record.get("pr") not in numbers:
                    continue
                owner = read_json(work / "owner.json")
                if not (
                    owner.get("finished")
                    or context.get("lifecycle") == 2
                    or live_use.owner_stopped(owner.get("process", context.get("process")))
                ):
                    continue
                if live_use.live_users(work):
                    continue
                plan = next((work / name for name in ("post_plan.json", "plan.json") if (work / name).is_file()), None)
                if not receipt and not plan:
                    shutil.rmtree(work)
                    continue
                if receipt.get("state") == "prepared" or not receipt and plan:
                    # The receipt's actor, or before a receipt the context's publisher.
                    eligible.append((work.name, record.get("pr"), receipt.get("actor") or context.get("publisher")))
        except (BlockingIOError, FileNotFoundError):
            continue
    if unreadable:
        # The round goes on to other work and this record stays unreadable until an operator repairs it.
        _raise_recovery(RECOVERY_BLOCKED)
    if not eligible:
        if unreadable:
            raise RecoveryWithheld("retained review publication record is unreadable; preserving workspace")
        return False
    runtime = worker.review_runtime = resolve(worker.cfg)
    from . import review_app

    repository = getattr(worker.gh, "review_repository", worker.gh.repo)
    # A retained review is published only by the identity that rendered it: the account, or the
    # review App for the PRs the App posts. Recover each identity's work in its own invocation.
    # Retained work names its publisher; work without one follows the PR's current assignment.
    app_login = review_app.app_login()
    groups = {}
    for name, pr, actor in eligible:
        if isinstance(actor, str) and actor:
            app = app_login is not None and actor == app_login
        else:
            app = isinstance(pr, int) and review_app.routes(repository, pr)
        groups.setdefault(app, []).append(name)
    results = []
    for app, names in sorted(groups.items()):
        command = runtime.command(
            "--recover-only",
            "--repo",
            repository,
            "--workdir",
            root,
            "--store",
            worker.cfg.store_dir,
            *[arg for name in names for arg in ("--recover-work", name)],
            *([str(numbers[0])] if len(numbers) == 1 else []),
        )
        env = {**os.environ, **review_app.engine_overrides()} if app else None
        code = subprocess.run(command, **({"env": env} if env is not None else {})).returncode
        results.append(code)
        # 0 published, 82 head changed, 84 nothing to recover, 87 superseded: nothing awaits an
        # operator or a retry. 85 and any other code, a signal included, may have lost the
        # acknowledgement of a write that succeeded, so the next round reconciles it.
        if code == 86:
            _raise_recovery(RECOVERY_BLOCKED)
        elif code not in (0, 82, 84, 87):
            _raise_recovery(RECOVERY_RETRY)
    result = subprocess.CompletedProcess([], next((code for code in results if code), 0))
    if result.returncode == 0:
        return True
    if 86 in results:
        from .config import log

        log("review recovery: paid output awaits its original publisher or record repair; affected heads withheld")
    if result.returncode not in (82, 84, 86, 87):
        raise RecoveryWithheld("rendered review output remains retained for publication retry")
    return False
