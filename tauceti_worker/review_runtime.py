"""Resolve one review engine for preparation, inference, publication and archive.

The source shim already supplies Tools. The review engine is Python source, so
the existing on-demand checkout works in both a shim and an installed Worker;
neither needs another distribution/pin in the launcher's inline dependencies.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .config import NoProgress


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

    def archive_sync(self, store, data_dir):
        """`runner/archive.py sync`, as the engine's `--sync-only` runs it."""
        archive = self.directory / "runner/archive.py"
        return [sys.executable, str(archive), "sync", "--store", str(store), "--data-dir", str(data_dir)]


def engine_directory(cfg) -> Path:
    """Where `resolve` keeps the review engine checkout; nothing is fetched or checked here."""
    override = os.environ.get("TAUCETI_REVIEW_ENGINE_DIR")
    if override:
        return Path(override).resolve()
    revision = os.environ.get("TAUCETI_REVIEW_REF")
    return cfg.state / "refs" / ("review-engine" + ("-" + revision if revision else ""))


# A lock-aware engine creates this file in the TauCetiData clone's `.git` and holds it across each
# archive sync; retention removes an old working tree only under it.
ARCHIVE_SYNC_LOCK = "tauceti-archive-sync.lock"
# What the worker holds around every archive sync it launches, and retention before moving a tree.
# Beside the clone, not in it, so it exists before the first sync makes the clone.
SYNC_ADMISSION_LOCK = ".tauceti-sync-admission.lock"


def admission_lock(clone) -> Path:
    return clone.parent / f"{clone.name}{SYNC_ADMISSION_LOCK}"


def takes_sync_lock(directory) -> bool:
    """Whether the engine checkout at `directory` syncs the archive without a working tree, under
    the archive sync lock. Unreadable means no."""
    try:
        text = (Path(directory) / "runner" / "archive.py").read_text()
    except (OSError, UnicodeDecodeError):
        return False
    return "def _checked_out(" in text and ARCHIVE_SYNC_LOCK in text


def engine_data_clone() -> Path:
    """The TauCetiData clone the review engine syncs by default (TauCetiReview `runner/cli.py`
    CACHE_DIR): under the worker's isolated home on Linux, where retention manages it."""
    cache = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    data = os.environ.get("TAUCETI_DATA_REPO", "TauCetiProject/TauCetiData").replace("/", "__")
    return Path(cache) / "tauceti-review" / "data" / data


@contextlib.contextmanager
def sync_admission(directory, clone):
    """Admit an archive sync of `clone` by the engine at `directory`: yields (admitted, the lock
    descriptors the archive process must inherit).

    Every sync runs holding the admission lock beside the clone, which retention also takes before it moves an old
    tree aside, so no two syncs the worker launches overlap, whatever their engines. An engine that
    ignores the archive sync lock also holds that lock once a lock-aware engine has created it, and
    runs only while the clone still has its index: without one the tree is gone (or was never
    checked out), and such an engine would rebuild or commit from it. The archive process inherits
    the locks, so they outlive the worker should it die mid-sync."""
    if clone is None:
        yield True, ()
        return
    git = clone / ".git"
    aware = takes_sync_lock(directory)
    with contextlib.ExitStack() as held:
        descriptors = []
        admission = admission_lock(clone)
        admission.parent.mkdir(parents=True, exist_ok=True)
        stream = held.enter_context(admission.open("a"))
        fcntl.flock(stream, fcntl.LOCK_EX)
        descriptors.append(stream.fileno())
        # Only after admission: the sync admitted before this one may have just created it.
        if not aware and not git.is_symlink() and (git / ARCHIVE_SYNC_LOCK).is_file():
            stream = held.enter_context((git / ARCHIVE_SYNC_LOCK).open("r"))  # never created here
            fcntl.flock(stream, fcntl.LOCK_EX)
            descriptors.append(stream.fileno())
        if not aware and os.path.lexists(git) and not (git / "index").exists():
            yield False, ()
            return
        # No clone yet: the engine makes one under the admission lock, which retention leaves
        # until a lock-aware sync has used it.
        yield True, tuple(descriptors)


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
    if not eligible:
        if unreadable:
            raise NoProgress("retained review publication record is unreadable; preserving workspace")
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
        results.append(subprocess.run(command, **({"env": env} if env is not None else {})).returncode)
    result = subprocess.CompletedProcess([], next((code for code in results if code), 0))
    if result.returncode == 0:
        return True
    if 86 in results:
        from .config import log

        log("review recovery: paid output awaits its original publisher or record repair; affected heads withheld")
    if result.returncode not in (82, 84, 86, 87):
        raise NoProgress("rendered review output remains retained for publication retry")
    return False
