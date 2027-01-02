"""Resolve a rebase task's later conflicts in parallel while the worker's serial replay works on the first.

A ``rebase_conflict`` or ``pre_rebase`` task replays its chain onto ``onto`` one commit at a time
(``repair_task.resolve_conflicts``) and hands each conflicting commit to an agent on the clean prefix
before it. On a large batch after a big change to ``main`` most of that time is agents resolving
conflicts one after another. Most of those conflicts are between one member and ``main``, so they do
not depend on the prefix.

When the replay first conflicts, the worker starts a ``Lookahead``: up to ``lookahead_helpers``
helpers (``TAUCETI_QUEUE_LOOKAHEAD_HELPERS``, default 16, half that for background work such as an open
batch's rebase onto ``main``, so the head's task comes first, and at most what the Lean job budget
allows, below), each resolving a later member's commit on ``onto`` alone, in a worktree of its own and a child
process (``python -m tauceti_queue.repair_lookahead run <job>``, as ``repair_parallel``'s group agents
run, since the agent path keeps per-process state). A helper runs ``repair_task.resolve_one``, the
serial path's own code for one conflict: the additive and numproj pre-passes, then the agent with its attempts and
explanation follow-up. An acceptable resolution is recorded under the batch's stored resolutions
(``repair_task.store_resolution``) keyed by ``onto``'s tree, so a rerun of the task, or a later task
of the batch whose prefix has the same inputs, also finds it.

The members given to helpers are those whose commit, cherry-picked onto ``onto``, conflicts in a path
that ``main`` changed since the chain's base (a conflict only with an earlier member's lines is the
serial replay's) and that did not land on ``main``, in chain order. Helpers share the task's packages,
prepared at ``onto``, and never fetch their own, so a chain in which a member changes the dependencies
gets no lookahead (``changes_dependencies``).

At each conflict the serial replay asks for the member (``wait``): a member no helper has started is
the serial path's own; a running one is waited for. A stored lookahead resolution is merged onto the
real prefix (``repair.recommit_resolution`` with ``made_on``) and checked exactly as a fresh
resolution is (conflict markers, review size, no-repair members, absorbed later members, the rest of
the replay); one that does not merge or is not acceptable is resolved by the serial agent as before.
The submitted chain goes through the queue's checks and staging as any other.

Builds: each helper's worktree has its own build lock, so the helpers' scoped builds run concurrently
(about half of an agent's time is its builds). Together with the serial path's build they stay within
the task's Lean job budget (``TAUCETI_REPAIR_LEAN_JOB_BUDGET``, default 24; decisions 219 and 231): the serial
build keeps the per-build cap (``TAUCETI_REPAIR_LEAN_JOBS``, default 16) and ``plan`` gives the helpers
the rest, which bounds both their number and each one's cap (by default 8 helpers at 1 job each). An agent's scoped build is small: on batch 457 a repair
unit running three agents peaked at about 4 GB of anonymous memory, against 55 to 64 GiB for the
worker's whole-library verification build, and the worker refuses an agent's whole-library build.
The repair slice's shared memory ceiling is the backstop for the rare large ``--dependents`` build.
Helpers share the task's ``.lake/packages`` read-only, so before the first helper starts the task
worktree replays the dependencies' build once (``_cache_packages``), the one step of a replay that
writes there.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

from tauceti_queue import chain as chain_tool
from tauceti_queue import repair, repair_audit, repair_lean_budget, repair_parallel, repair_sandbox, repair_tools
from tauceti_queue.repair import git

DEPENDENCY_FILES = ("lean-toolchain", "lake-manifest.json")
DEFAULT_HELPERS = 16


def helpers_default() -> int:
    """``TAUCETI_QUEUE_LOOKAHEAD_HELPERS`` (default 16); 0 turns the lookahead off."""
    try:
        return max(0, int(os.environ.get("TAUCETI_QUEUE_LOOKAHEAD_HELPERS") or DEFAULT_HELPERS))
    except ValueError:
        return DEFAULT_HELPERS


def log(message: str) -> None:
    from tauceti_queue import repair_task

    repair_task.log(message)


def changes_dependencies(clone: Path, task) -> bool:
    """Whether a member of the task's chain changes ``lean-toolchain`` or ``lake-manifest.json``. The
    helpers share the task's packages, prepared at ``onto``, which the serial path re-fetches at such a
    member; a chain like that is resolved serially only."""
    return bool(git(clone, "log", "--format=%H", f"{task.base}..{task.tip}", "--", *DEPENDENCY_FILES).strip())


def configured_helpers(cfg, task) -> int:
    """``cfg.lookahead_helpers`` for the head's task, half that (at least one) for background work,
    which leaves the head's task the larger share of agents."""
    from tauceti_queue import repair_task

    helpers = int(cfg.lookahead_helpers)
    return max(1, helpers // 2 if repair_task.background_task(task) else helpers)


def plan(cfg, task, env: dict | None = None) -> tuple[int, int | None]:
    """The task's helpers and each helper build's Lean job cap (None: uncapped), within the task's Lean
    job budget (``repair_sandbox.lean_job_budget``). The serial path's build keeps the per-build cap
    and runs beside the helpers' builds, so the helpers share what the budget leaves: at most that many
    helpers (``configured_helpers`` at most), each capped at the per-build cap or an equal share of
    the rest, whichever is smaller. With the defaults (16 helpers, 16 jobs a build, a budget of 24) that
    is 8 helpers at 1 job each. A budget no larger than the per-build cap still leaves one helper at
    one job. Without a per-build cap or without a budget the configured helpers run at the per-build
    cap, as before."""
    from tauceti_queue import repair_sandbox

    helpers = configured_helpers(cfg, task)
    per_build = repair_sandbox.lean_jobs(env)
    budget = repair_sandbox.lean_job_budget(env)
    if per_build is None or budget is None:
        return helpers, per_build

    def split(per_build: int, budget: int) -> tuple[int, int]:
        share = max(1, budget - per_build)
        count = min(helpers, share)
        return count, max(1, min(per_build, share // count))

    # Within the host-wide budget (``repair_lean_budget``): while another worker's critical task
    # builds wider this task's serial build is narrowed and its budget shrinks in proportion, and the
    # helpers' jobs are reserved with the serial grant in one allocation.
    return repair_lean_budget.plan_lookahead(per_build, budget, split)


def helper_count(cfg, task, env: dict | None = None) -> int:
    """The task's helpers (``plan``)."""
    return plan(cfg, task, env)[0]


class Lookahead:
    """The helpers of one rebase task; see the module docstring. ``after`` is the first conflicting
    commit, which the serial replay resolves itself."""

    def __init__(
        self,
        cfg,
        task,
        worktree: Path,
        logdir: Path,
        cancel: threading.Event,
        env_lake,
        artifacts,
        *,
        after,
        skip: frozenset[str] = frozenset(),
    ):
        self.cfg, self.task, self.worktree, self.logdir = cfg, task, worktree, logdir
        self.skip = skip  # commits the serial path reuses a resolution for (`repair_task.seed_pre_rebased`)
        self.env_lake, self.artifacts = env_lake, artifacts
        self.task_cancel = cancel
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.futures: dict[str, concurrent.futures.Future] = {}
        self.taken: set[str] = set()
        self.free: list[Path] = []
        self.made: list[Path] = []
        self.agent_records: list[dict] = []
        # Taken now, before the serial agent's run changes this process's environment for its provider.
        self.environment = dict(os.environ)
        from tauceti_queue import repair_task

        self.providers, _skipped = repair_task.select_providers(cfg)
        helpers, jobs = plan(cfg, task, self.environment)
        # Each helper's agent and its builds take this cap (``repair.agent_environment``), and so do the
        # builds the helper runs itself with ``env_lake`` (the numproj pre-pass, ``repair_numproj``).
        self.helper_env_lake = env_lake
        if jobs is not None:
            self.environment[repair_sandbox.LEAN_JOBS_VARIABLE] = str(jobs)
            if env_lake is not None:
                self.helper_env_lake = {**env_lake, repair_sandbox.LEAN_JOBS_VARIABLE: str(jobs)}
        log(f"lookahead: {helpers} helper(s), {jobs or 'uncapped'} Lean job(s) per helper build")
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=helpers, thread_name_prefix="lookahead")
        if not cfg.seed_packages:
            self._cache_packages()
        self.feeder = threading.Thread(target=self._feed, args=(after,), name="lookahead-feeder", daemon=True)
        self.feeder.start()

    def stopped(self) -> bool:
        return self.stop.is_set() or self.task_cancel.is_set()

    def candidates(self, after: str):
        """The later commits a helper resolves, in chain order (module docstring)."""
        clone, task = self.cfg.clone, self.task
        landed = chain_tool.landed_prs(clone, task.base, task.onto)
        changed = set(git(clone, "diff", "--name-only", task.base, task.onto).split("\n")) - {""}
        from tauceti_queue import repair_task

        for commit in chain_tool.chain_commits(clone, after, task.tip):
            if self.stopped():
                return
            parent = commit.parents[0]
            if commit.source_pr and chain_tool.landed_commit(landed, commit.source_pr):
                continue
            if commit.tree == chain_tool.tree_of(clone, parent) or commit.sha in self.skip:
                continue
            merged = chain_tool.merge_trees(clone, task.onto, commit.sha, merge_base=parent)
            if merged.clean or not changed.intersection(merged.conflict_paths):
                continue
            if repair_task.applicable_resolution(clone, task.batch_id, commit.sha, task.onto):
                continue  # resolved already from the same inputs, by an earlier run or task of the batch
            if next(repair_task.transferable_resolutions(clone, task.batch_id, commit.sha, task.onto), None):
                continue  # resolved by an earlier task of the batch in a way that carries over (ref-563)
            yield commit

    def _cache_packages(self) -> None:
        """Replay the dependencies' build in the task worktree once (``lake build Mathlib``). Lake moves a
        replayed artifact into its artifact cache, which writes in ``.lake/packages``; the helpers share
        the task's packages read-only, so they replay nothing there themselves. It runs at ``onto``
        before any agent builds, at the per-build cap (a replay is no reason to hold a boost), and the
        task's cancellation stops it. Never fails."""
        from tauceti_worker.processes import owned_process

        try:
            # At the target, whose dependencies the helpers build against; the serial replay checks the
            # worktree out at each conflict itself.
            git(self.worktree, "checkout", "--quiet", "--force", "--detach", self.task.onto)
            jobs = repair_sandbox.jobs_env(self.env_lake)  # not as a ``build``: never boosted
            env = {**(self.env_lake or os.environ), **jobs}
            argv = repair_sandbox.sandboxed_lake(
                [*self.cfg.lake, "build", "Mathlib"], self.worktree, env, extra_env=jobs
            )
            with (
                repair_tools.build_lock(self.worktree, log=lambda *a, **k: None),
                (self.logdir / "lookahead-packages.log").open("ab") as output,
                owned_process(
                    argv, cwd=self.worktree, env=env, stdin=subprocess.DEVNULL, stdout=output, stderr=output
                ) as proc,
            ):
                while proc.poll() is None:
                    if self.task_cancel.wait(0.5):
                        proc.terminate()
                        proc.wait()
            log(f"task {self.task.task_id}: lookahead packages replayed, exit {proc.returncode}")
        except Exception as error:  # noqa: BLE001 - the helpers' builds report what is missing
            log(f"task {self.task.task_id}: lookahead packages not replayed: {type(error).__name__}: {error}")

    def _feed(self, after: str) -> None:
        try:
            for commit in self.candidates(after):
                with self.lock:
                    if self.stopped() or commit.sha in self.taken:
                        continue
                    self.futures[commit.sha] = self.pool.submit(self._resolve, commit.sha, commit.source_pr)
        except Exception as error:  # noqa: BLE001 - the serial replay goes on without more helpers
            log(f"task {self.task.task_id}: lookahead stopped choosing members: {type(error).__name__}: {error}")

    def wait(self, commit: str) -> None:
        """The serial replay reached ``commit``: no helper starts it from now on, and a running one is
        waited for (its resolution, if any, is then stored)."""
        with self.lock:
            self.taken.add(commit)
            future = self.futures.get(commit)
        if future is None or future.cancel():
            return
        log(f"task {self.task.task_id}: waiting for the lookahead resolution of {commit[:12]}")
        with contextlib.suppress(Exception):
            future.result()

    def _checkout(self) -> Path:
        """A helper worktree at ``onto``, free of whatever an earlier member's agent left in it."""
        with self.lock:
            if self.free:
                path = self.free.pop()
            else:
                path = self.cfg.root / "worktrees" / f"task-{self.task.task_id}-lookahead-{len(self.made) + 1}"
                self.made.append(path)
        if repair.checkout_worktree(self.worktree, self.task.onto, path):
            return path
        packages = self.worktree / ".lake" / "packages"
        if self.cfg.seed_packages:
            repair.link_shared_packages(path, self.cfg.seed_packages)
        elif packages.is_dir() or packages.is_symlink():
            repair.link_shared_packages(path, packages.resolve())
        if self.cfg.worker_audits:
            from tauceti_queue import repair_task

            repair_audit.write_settings(
                path,
                base=self.task.validation_base,
                tools_root=self.cfg.root / repair_audit.TOOLS_DIR,
                lake=tuple(self.cfg.lake),
                policy_commit=self.task.extra.get("policy_commit"),
                priority=repair_task.heavy_check_priority(self.task),
                full=repair_task.whole_library_checks(self.task),
                critical=repair_task.pre_rebased(self.task) is not None,
            )
        return path

    def _resolve(self, commit: str, source_pr: str) -> None:
        if self.stopped():
            return
        from tauceti_queue import repair_task

        if not self.providers:
            return
        try:
            path = self._checkout()
        except Exception as error:  # noqa: BLE001 - the serial replay resolves it instead
            log(f"task {self.task.task_id}: no lookahead worktree for {commit[:12]}: {error}")
            return
        try:
            result = self._run_child(path, commit, source_pr, self.providers)
        finally:
            with self.lock:
                self.free.append(path)
        with self.lock:
            self.agent_records.extend(result.get("agents") or [])
        if result.get("status") == "ok" and not self.stopped():
            repair_task.store_resolution(self.cfg.clone, self.task.batch_id, commit, self.task.onto, result["tip"])
            log(f"task {self.task.task_id}: lookahead resolved {source_pr}'s commit {commit[:12]} on the target")
        else:
            log(
                f"task {self.task.task_id}: lookahead left {source_pr}: {result.get('status')} {result.get('reason') or ''}"
            )

    def _run_child(self, path: Path, commit: str, source_pr: str, providers: list[str]) -> dict:
        directory = self.cfg.tasks_dir / self.task.task_id / "lookahead" / commit[:12]
        logdir = self.logdir / f"lookahead-{commit[:12]}"
        directory.mkdir(parents=True, exist_ok=True)
        logdir.mkdir(parents=True, exist_ok=True)
        result_path = directory / "result.json"
        result_path.unlink(missing_ok=True)
        job = {
            "cfg": repair_parallel.config_to_json(self.cfg),
            "task": self.task.to_json(),
            "worktree": str(path),
            "commit": commit,
            "source_pr": source_pr,
            "logdir": str(logdir),
            "state_dir": str(directory),
            "result": str(result_path),
            "env_lake": self.helper_env_lake,
            "artifacts": self.artifacts,
            "providers": list(providers),
        }
        job_path = directory / "job.json"
        job_path.write_text(json.dumps(job, default=str))
        env = dict(self.environment)
        if self.cfg.api_key:
            env[repair_parallel.API_KEY_ENV] = self.cfg.api_key
        _stopped, returncode = repair_parallel.run_child(
            ["tauceti_queue.repair_lookahead", "run", str(job_path)],
            logdir / "runner.log",
            env,
            lambda: self.stop.wait(0.2) or self.task_cancel.is_set(),
        )
        if result_path.exists():
            return json.loads(result_path.read_text())
        return {"status": "failed", "reason": f"the lookahead runner exited {returncode}"}

    def close(self) -> None:
        """Stop every helper (a running agent is terminated) and remove the worktrees."""
        self.stop.set()
        with self.lock:
            for future in self.futures.values():
                future.cancel()
        self.pool.shutdown(wait=True)
        self.feeder.join()
        if not self.cfg.keep_worktree:
            for path in self.made:
                with contextlib.suppress(Exception):
                    repair.remove_worktree(self.worktree, path)


def run_job(job_path: Path) -> int:
    """The child's entry: resolve the job's commit on the task's ``onto`` with ``repair_task.resolve_one``
    and write ``{"status", "tip", "reason", "agents"}`` to the job's result file. SIGTERM cancels."""
    from tauceti_queue import repair_task

    job = json.loads(job_path.read_text())
    cfg = repair_parallel.config_from_json(job["cfg"], repair_task.RunnerConfig)
    task = repair_task.Task.from_json(job["task"])
    repair_task.require_task_execution(cfg=cfg, task=task)
    cfg.api_key = os.environ.pop(repair_parallel.API_KEY_ENV, None) or None
    cancel = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: cancel.set())
    commit, source_pr, onto = job["commit"], job["source_pr"], task.onto
    worktree = Path(job["worktree"])
    agents: list[dict] = []

    def accept(tip: str, report: dict):
        if not report["ok"] or report["unexplained"]:
            return None
        problem = repair_task.no_repair_problem(cfg.clone, task, source_pr, onto, tip)
        if problem:
            report["problems"].append(problem)
            report["ok"] = False
            return None
        return True

    entry = {
        "kind": "conflict",
        "source_pr": source_pr,
        "commit": commit,
        "paths": list(chain_tool.merge_trees(cfg.clone, onto, commit, merge_base=f"{commit}^").conflict_paths),
        "onto": onto,
        "message": f"replaying the chain onto {onto[:12]} conflicts at {source_pr}",
        "pending": [],
        "clean_prefix_tip": onto,
        "landed_on_base": [],
    }
    try:
        result = repair_task.resolve_one(
            cfg,
            task,
            worktree,
            Path(job["logdir"]),
            cancel,
            repair_parallel.GroupState(Path(job["state_dir"])),
            job["env_lake"],
            prefix=onto,
            commit=commit,
            entry=entry,
            artifacts=job["artifacts"],
            agent_records=agents,
            accept=accept,
            label=f"lookahead-{commit[:12]}",
            providers=job["providers"],
        )
        record = {"status": result["status"], "tip": result.get("tip"), "reason": result.get("reason")}
    except Exception as error:  # noqa: BLE001 - the serial replay resolves it instead
        record = {"status": "failed", "reason": f"{type(error).__name__}: {error}"}
    record["agents"] = agents
    result_path = Path(job["result"])
    tmp = result_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, default=str))
    os.replace(tmp, result_path)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tauceti_queue.repair_lookahead", description=__doc__.split("\n\n")[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="resolve one commit on the target from its job file (the worker's child)")
    run.add_argument("job", type=Path)
    args = parser.parse_args(argv)
    return run_job(args.job)


if __name__ == "__main__":
    sys.exit(main())
