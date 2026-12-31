"""Declarative, portable supervision for persistent Tau Ceti workers.

The manager owns desired-state reconciliation.  Terminal multiplexers are deliberately only
viewers: a tmux session created here tails durable logs and can disappear without affecting work.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import dataclasses
import fcntl
import json
import math
import os
import plistlib
import re
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import textwrap
import time
import tomllib
import uuid
from pathlib import Path
from typing import NoReturn

from . import worker_scopes
from .config import PROGRESS_STRATEGIES, positive_integer, security_audit_problem, validate_extra_roadmap_prompt
from .constants import (
    AGENTS,
    ALLOWED_TASKS,
    CONFIGURED_TASKS,
    DRAIN_SIGNAL,
    EX_HALTED,
    EXPLICIT_TASKS,
    MAX_OPEN_PRS,
    PROGRESS_MAX_OPEN,
)
from .github import unselected_github_env, validate_github_account
from .paths import HERE, ensure_ssl_cert_file, entry_cmd, fleet_dir, self_argv, self_env
from .quota import PACE_PROVIDERS, effective_pace_specs, pace_env, parse_pace_curve
from .round import signal_group
from .runtime_status import STATUS_ENV, StatusPublisher, atomic_json, read_json
from .runtime_status import update_status as update_status

CONFIG_VERSION = 1
DEFAULT_INTERVAL = 2.0
TMUX_SESSION = "tauceti-workers"
_WORKER_KEYS = {
    "conf",
    "max_open_prs",
    "github_state_url",
    "github_state_token_file",
    "id",
    "github_account",
    "github",
    "forgejo",
    "new_pr_forge",
    "prefer_forge",
    "review_first",
    "enabled",
    "agent",
    "only",
    "sandbox",
    "ignore_quota",
    "auto_refresh",
    "roadmap_only",
    "roadmap_skip",
    "all_roadmaps",
    "roadmap_targets",
    "roadmap_targets_fallback",
    "goal",
    "goal_only",
    "roadmap_extra_identities",
    "respect_claims",
    "own_branches",
    "progress_strategy",
    "progress_max_open",
    "progress_skip",
    "reactions",
    "extra_roadmap_prompt",
    "self_tested",
    "full_quality",
    "audits",
    "audits_per_day",
    "source",
    "author_model",
    "author_effort",
    "pace",
    "pace_claude",
    "pace_codex",
    "pace_agy",
    "stream",
    "isolate_home",
    "restart",
    "env",
    "claude_billing",
    "budget",
    "anthropic_api_key_file",
}

WORKERS_EPILOG = """\
quickstart:
  tauceti workers add                         add workerN and start the manager
  tauceti workers add reviewer --only review  add a focused reviewer
  tauceti workers                             inspect desired and actual state
  tauceti workers logs --follow reviewer      follow its durable log

hand-edited config:
  tauceti workers edit                        create or edit workers.toml
  tauceti workers apply --check               validate without reconciling
  tauceti workers apply                       reconcile, starting a manager if needed

long-running service:
  tauceti workers service install             install and start the native user service
  tauceti workers service status              inspect the native user service
  tauceti workers manager-stop                stop a detached manager and its workers
  tauceti workers manager-stop --leave-workers
                                              stop only the manager

configuration (first that is set wins):
  tauceti workers --config PATH apply         an explicit file, before the action
  $TAUCETI_WORKERS_CONFIG                     exact default config path
  $TAUCETI_CONFIG_HOME                        directory holding workers.toml
  $XDG_CONFIG_HOME                            root holding tauceti/workers.toml
  platform default                            macOS Application Support, else ~/.config/tauceti

  tauceti workers import workers.conf         import the legacy line-oriented format once

full reference:
  https://github.com/TauCetiProject/TauCetiWorker/blob/main/docs/workers.md
"""


class WorkersError(Exception):
    pass


def workers_die(message: str) -> NoReturn:
    print(f"tauceti workers: {message}", file=sys.stderr)
    raise SystemExit(2)


def config_home() -> Path:
    override = os.environ.get("TAUCETI_CONFIG_HOME")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg).expanduser() / "tauceti"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "tauceti"
    return Path.home() / ".config" / "tauceti"


def default_workers_config() -> Path:
    override = os.environ.get("TAUCETI_WORKERS_CONFIG")
    return Path(override).expanduser() if override else config_home() / "workers.toml"


MANAGER_LOG_BYTES = 16 * 1024**2


def rotate_log(path: Path, limit: int = MANAGER_LOG_BYTES) -> None:
    """Keep one previous generation of the log this process writes to, once it passes ``limit``.

    Called by the manager while it holds manager.lock, so concurrent starters cannot rotate the
    winner's log. Each of stdout and stderr moves to the fresh file only if it wrote the old one."""
    try:
        info = path.stat()
        if info.st_size <= limit:
            return
        streams = []
        for stream in (1, 2):
            with contextlib.suppress(OSError):
                current = os.fstat(stream)
                if (current.st_dev, current.st_ino) == (info.st_dev, info.st_ino):
                    streams.append(stream)
        if not streams:
            return
        path.replace(path.with_name(path.name + ".1"))
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            for stream in streams:
                os.dup2(fd, stream)
        finally:
            os.close(fd)
    except OSError:
        pass  # a missing or unmovable log never prevents running the manager


# Per-host policy files kept in the workers state directory beside each `<worker id>.json`
# status file: `retention.LAKE_STORE_POLICY` and `round_storage.policy_path()`.
HOST_POLICY_IDS = frozenset({"lake-store", "round-storage"})


def workers_state_dir() -> Path:
    override = os.environ.get("TAUCETI_WORKERS_STATE_DIR")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg:
        return Path(xdg).expanduser() / "tauceti" / "workers"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "tauceti" / "state" / "workers"
    return Path.home() / ".local" / "state" / "tauceti" / "workers"


def workers_runtime_dir() -> Path:
    override = os.environ.get("TAUCETI_RUNTIME_DIR")
    if override:
        root = Path(override).expanduser()
    elif os.environ.get("XDG_RUNTIME_DIR"):
        root = Path(os.environ["XDG_RUNTIME_DIR"]) / "tauceti"
    else:
        root = Path("/tmp") / f"tauceti-{os.getuid()}"
    try:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        raise WorkersError(f"cannot create runtime directory {root}: {exc}") from None
    try:
        owner = root.stat().st_uid
    except OSError as exc:
        raise WorkersError(f"cannot inspect runtime directory {root}: {exc}") from None
    if owner != os.getuid():
        raise WorkersError(f"refusing runtime directory not owned by uid {os.getuid()}: {root}")
    try:
        root.chmod(0o700)
    except OSError as exc:
        raise WorkersError(f"cannot secure runtime directory {root}: {exc}") from None
    if root.stat().st_mode & 0o077:
        raise WorkersError(f"runtime directory is accessible by other users: {root}")
    return root


def _string(value, where: str, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str):
        raise WorkersError(f"{where} must be a string")
    return value


def _boolean(value, where: str) -> bool:
    if not isinstance(value, bool):
        raise WorkersError(f"{where} must be true or false")
    return value


def _strings(value, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise WorkersError(f"{where} must be an array of strings")
    return tuple(value)


def _roadmap_targets(value, where: str) -> str | None:
    path = _string(value, where, optional=True)
    if path is not None and not Path(path).is_absolute():
        raise WorkersError(f"{where} must be an absolute path")
    return path


def _goal(value, where: str) -> str | None:
    """A goal name, "" for an explicit none, or None when unset: a worker launched with either of the
    first two overrides the TAUCETI_GOAL and TAUCETI_GOAL_ONLY its manager inherited."""
    name = _string(value, where, optional=True)
    if name is None or not name.strip():
        return None if name is None else ""
    from .config import Die
    from .targets import check_goal_name

    try:
        return check_goal_name(name.strip())
    except Die as error:
        raise WorkersError(f"{where}: {error}") from None


def _extra_roadmap_prompt(value, where: str) -> str | None:
    """Operator guidance for roadmap rounds, checked at the configuration boundary like `pace`: a blank
    or oversized value is a bad line in workers.toml, not a worker that dies on launch."""
    text = _string(value, where, optional=True)
    if text is None:
        return None
    try:
        return validate_extra_roadmap_prompt(text)
    except ValueError as e:
        raise WorkersError(f"{where}: {e}") from None


def _own_branches(value, where: str) -> str | None:
    pattern = _string(value, where, optional=True)
    if pattern is not None:
        try:
            re.compile(pattern)
        except re.error as e:
            raise WorkersError(f"{where}: not a regular expression ({e})") from None
    return pattern


def _pace(value, where: str) -> str | None:
    """A pacing curve, checked here at the CONFIGURATION boundary. Without this a typo passes `workers
    apply --check`, and the manager discovers it only by launching a worker that rejects its own --pace
    and dies — which reads as a crash-looping worker rather than a bad line in workers.toml."""
    spec = _string(value, where, optional=True)
    if spec is not None:
        try:
            parse_pace_curve(spec)
        except ValueError as e:
            raise WorkersError(f"{where}: {e}") from None
    return spec


def _pacing_environment(spec: dict, inherited=None) -> dict:
    """The child environment after its env table and matching pacing flags apply."""
    values = {**(os.environ if inherited is None else inherited), **(spec.get("env") or {})}
    for name, variable in (("pace", "TAUCETI_PACE"), *((f"pace_{p}", pace_env(p)) for p in PACE_PROVIDERS)):
        if spec.get(name) is not None:
            values[variable] = spec[name]
    return values


# Names the manager or the worker's own bootstrap owns. Setting one from the config would break the
# thing it configures, and the failure would read as a worker bug rather than a configuration error:
# the first four decide which state file the worker heartbeats into, whether it knows it is managed,
# where its log goes, and which fd is its parent pipe. TAUCETI_DATA_HOME is worse than broken —
# isolate_home() reads it as an "isolation completed" sentinel, so presetting it would silently skip
# credential isolation and run the worker on the operator's own account.
_RESERVED_ENV = frozenset(
    {STATUS_ENV, "TAUCETI_MANAGED", "TAUCETI_LOG_FILE", "TAUCETI_PARENT_PIPE_FD", "TAUCETI_DATA_HOME"}
)

# A POSIX-portable variable name, which is also what a shell can refer to. `execve` accepts more, but
# a name like `1A` or `A-B` can only be reached by contortion, so it is far likelier to be a typo.
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")

# Aggregate cap on one worker's table. The spec reaches the runner as a single command-line argument,
# so an unbounded table becomes E2BIG at launch; refuse it while it is still a configuration error the
# operator can see. Generous next to anything a build setting needs.
_ENV_MAX_BYTES = 16 * 1024


def _env_pairs(value, where: str) -> tuple[tuple[str, str], ...]:
    """A table of environment variables for one worker, normalized to sorted (name, value) pairs.

    Values must be strings: TOML would happily give us `1` for a variable whose consumer expects
    `"1"`, and silently stringifying it hides the mistake in the one place it matters. Names must be
    POSIX-portable, and a value may not contain a NUL — TOML accepts `\\u0000`, `execve` does not, and
    the resulting launch failure would surface as an unexplained restart loop rather than as a
    rejected configuration. This table is not a secret store; see the field's documentation."""
    if not isinstance(value, dict):
        raise WorkersError(f"{where} must be a table of environment variables")
    pairs = []
    for name, item in value.items():
        if not isinstance(name, str) or not _ENV_NAME.match(name):
            raise WorkersError(f"{where} has an invalid variable name: {name!r}")
        if name in _RESERVED_ENV:
            raise WorkersError(f"{where}.{name} is set by the worker itself and cannot be overridden")
        if not isinstance(item, str):
            raise WorkersError(f'{where}.{name} must be a string (quote it, e.g. "1")')
        if "\0" in item:
            raise WorkersError(f"{where}.{name} must not contain a NUL byte")
        pairs.append((name, item))
    total = sum(len(name) + len(item) + 2 for name, item in pairs)
    if total > _ENV_MAX_BYTES:
        raise WorkersError(f"{where} is too large ({total} bytes; the limit is {_ENV_MAX_BYTES})")
    return tuple(sorted(pairs))


@dataclasses.dataclass(frozen=True)
class WorkerSpec:
    id: str
    conf: str | None = None
    max_open_prs: int = MAX_OPEN_PRS
    github_state_url: str | None = None
    github_state_token_file: str | None = None
    github_account: str | None = None
    github: bool = True
    forgejo: bool = False
    new_pr_forge: str | None = None
    prefer_forge: str | None = None  # offer this forge's PR work before the other's (multi_source)
    review_first: bool = False  # offer re-reviews and first reviews before other PR work (multi_source)
    enabled: bool = True
    agent: str = "auto"
    only: tuple[str, ...] = ()
    sandbox: str = "host"
    ignore_quota: bool = False
    auto_refresh: bool = False
    claude_billing: str = "subscription"
    budget: bool = False
    anthropic_api_key_file: str | None = None
    roadmap_only: str | None = None
    roadmap_skip: tuple[str, ...] = ()
    # None leaves TAUCETI_ALL_ROADMAPS as the runner inherits it; False and True override it.
    all_roadmaps: bool | None = None
    roadmap_targets: str | None = None
    roadmap_targets_fallback: bool = False
    goal: str | None = None
    goal_only: bool = False
    roadmap_extra_identities: tuple[str, ...] = ()
    respect_claims: bool = True
    own_branches: str | None = None
    progress_strategy: str | None = None
    progress_max_open: int | None = None
    progress_skip: tuple[str, ...] = ()
    reactions: bool = True
    extra_roadmap_prompt: str | None = None
    self_tested: bool = False
    # None inherits $TAUCETI_FULL_QUALITY (every quality-pass check when unset); True and False are
    # explicit, kept in the definition and passed as --full-quality / --not-full-quality.
    full_quality: bool | None = None
    audits: bool = False
    audits_per_day: int | None = None  # None leaves TAUCETI_AUDITS_PER_DAY to the worker's environment
    source: str | None = None
    author_model: str | None = None
    author_effort: str | None = None
    pace: str | None = None
    pace_claude: str | None = None
    pace_codex: str | None = None
    pace_agy: str | None = None
    stream: bool = False
    isolate_home: bool = False
    restart: str = "always"
    # Extra environment for this worker's process tree, as sorted (name, value) pairs so the spec stays
    # hashable and its fingerprint is order-independent.
    env: tuple[tuple[str, str], ...] = ()

    @staticmethod
    def from_dict(raw: dict, index: int) -> WorkerSpec:
        if not isinstance(raw, dict):
            raise WorkersError(f"workers[{index}] must be a table")
        unknown = sorted(set(raw) - _WORKER_KEYS)
        if unknown:
            raise WorkersError(f"workers[{index}] has unknown field(s): {', '.join(unknown)}")
        wid = _string(raw.get("id"), f"workers[{index}].id")
        assert wid is not None
        if not wid or len(wid) > 40 or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-" for c in wid):
            raise WorkersError(f"workers[{index}].id must match [a-z0-9-]+ and be at most 40 characters")
        if wid in HOST_POLICY_IDS:
            raise WorkersError(f"workers[{index}].id {wid!r} is reserved: {wid}.json is a host policy file")
        enabled = _boolean(raw.get("enabled", True), f"workers[{index}].enabled")
        agent = _string(raw.get("agent", "auto"), f"workers[{index}].agent")
        if agent not in AGENTS:
            raise WorkersError(f"workers[{index}].agent must be one of: {', '.join(AGENTS)}")
        only = _strings(raw.get("only", []), f"workers[{index}].only")
        bad_tasks = [task for task in only if task not in (*ALLOWED_TASKS, *CONFIGURED_TASKS, *EXPLICIT_TASKS)]
        if bad_tasks:
            raise WorkersError(f"workers[{index}].only has unknown task(s): {', '.join(bad_tasks)}")
        sandbox = _string(raw.get("sandbox", "host"), f"workers[{index}].sandbox")
        if sandbox not in ("host", "bubble"):
            raise WorkersError(f"workers[{index}].sandbox must be 'host' or 'bubble'")
        restart = _string(raw.get("restart", "always"), f"workers[{index}].restart")
        if restart not in ("always", "on-failure", "never"):
            raise WorkersError(f"workers[{index}].restart must be 'always', 'on-failure', or 'never'")
        try:
            cutoff = positive_integer(raw.get("max_open_prs", MAX_OPEN_PRS))
        except ValueError as error:
            raise WorkersError(f"workers[{index}].max_open_prs {error}") from None
        if not isinstance(raw.get("max_open_prs", MAX_OPEN_PRS), int):
            raise WorkersError(f"workers[{index}].max_open_prs must be an integer")
        per_day = raw.get("audits_per_day")
        if per_day is not None and (type(per_day) is not int or per_day < 0):
            raise WorkersError(f"workers[{index}].audits_per_day must be a non-negative integer")
        strategy = _string(raw.get("progress_strategy"), f"workers[{index}].progress_strategy", optional=True)
        if strategy is not None and strategy not in PROGRESS_STRATEGIES:
            raise WorkersError(f"workers[{index}].progress_strategy must be one of: {', '.join(PROGRESS_STRATEGIES)}")
        reports = raw.get("progress_max_open")
        if reports is not None and (isinstance(reports, bool) or not isinstance(reports, int) or reports < 1):
            raise WorkersError(f"workers[{index}].progress_max_open must be a positive integer")
        spec = WorkerSpec(
            id=wid,
            conf=_string(raw.get("conf"), f"workers[{index}].conf", optional=True),
            max_open_prs=cutoff,
            github_state_url=_string(raw.get("github_state_url"), f"workers[{index}].github_state_url", optional=True),
            github_state_token_file=_string(
                raw.get("github_state_token_file"), f"workers[{index}].github_state_token_file", optional=True
            ),
            enabled=enabled,
            agent=agent,
            github_account=_string(raw.get("github_account"), f"workers[{index}].github_account", optional=True),
            github=_boolean(raw.get("github", True), f"workers[{index}].github"),
            forgejo=_boolean(raw.get("forgejo", False), f"workers[{index}].forgejo"),
            new_pr_forge=_string(raw.get("new_pr_forge"), f"workers[{index}].new_pr_forge", optional=True),
            prefer_forge=_string(raw.get("prefer_forge"), f"workers[{index}].prefer_forge", optional=True),
            review_first=_boolean(raw.get("review_first", False), f"workers[{index}].review_first"),
            only=only,
            sandbox=sandbox,
            ignore_quota=_boolean(raw.get("ignore_quota", False), f"workers[{index}].ignore_quota"),
            auto_refresh=_boolean(raw.get("auto_refresh", False), f"workers[{index}].auto_refresh"),
            claude_billing=_string(raw.get("claude_billing", "subscription"), f"workers[{index}].claude_billing"),
            budget=_boolean(raw.get("budget", False), f"workers[{index}].budget"),
            anthropic_api_key_file=_string(
                raw.get("anthropic_api_key_file"), f"workers[{index}].anthropic_api_key_file", optional=True
            ),
            roadmap_only=_string(raw.get("roadmap_only"), f"workers[{index}].roadmap_only", optional=True),
            roadmap_skip=_strings(raw.get("roadmap_skip", []), f"workers[{index}].roadmap_skip"),
            all_roadmaps=None
            if raw.get("all_roadmaps") is None
            else _boolean(raw["all_roadmaps"], f"workers[{index}].all_roadmaps"),
            roadmap_targets=_roadmap_targets(raw.get("roadmap_targets"), f"workers[{index}].roadmap_targets"),
            roadmap_targets_fallback=_boolean(
                raw.get("roadmap_targets_fallback", False), f"workers[{index}].roadmap_targets_fallback"
            ),
            goal=_goal(raw.get("goal"), f"workers[{index}].goal"),
            goal_only=_boolean(raw.get("goal_only", False), f"workers[{index}].goal_only"),
            roadmap_extra_identities=_strings(
                raw.get("roadmap_extra_identities", []), f"workers[{index}].roadmap_extra_identities"
            ),
            self_tested=_boolean(raw.get("self_tested", False), f"workers[{index}].self_tested"),
            full_quality=None
            if raw.get("full_quality") is None
            else _boolean(raw["full_quality"], f"workers[{index}].full_quality"),
            audits=_boolean(raw.get("audits", False), f"workers[{index}].audits"),
            audits_per_day=per_day,
            respect_claims=_boolean(raw.get("respect_claims", True), f"workers[{index}].respect_claims"),
            own_branches=_own_branches(raw.get("own_branches"), f"workers[{index}].own_branches"),
            progress_strategy=strategy,
            progress_max_open=reports,
            progress_skip=_strings(raw.get("progress_skip", []), f"workers[{index}].progress_skip"),
            reactions=_boolean(raw.get("reactions", True), f"workers[{index}].reactions"),
            extra_roadmap_prompt=_extra_roadmap_prompt(
                raw.get("extra_roadmap_prompt"), f"workers[{index}].extra_roadmap_prompt"
            ),
            source=_string(raw.get("source"), f"workers[{index}].source", optional=True),
            author_model=_string(raw.get("author_model"), f"workers[{index}].author_model", optional=True),
            author_effort=_string(raw.get("author_effort"), f"workers[{index}].author_effort", optional=True),
            pace=_pace(raw.get("pace"), f"workers[{index}].pace"),
            pace_claude=_pace(raw.get("pace_claude"), f"workers[{index}].pace_claude"),
            pace_codex=_pace(raw.get("pace_codex"), f"workers[{index}].pace_codex"),
            pace_agy=_pace(raw.get("pace_agy"), f"workers[{index}].pace_agy"),
            stream=_boolean(raw.get("stream", False), f"workers[{index}].stream"),
            isolate_home=_boolean(raw.get("isolate_home", False), f"workers[{index}].isolate_home"),
            restart=restart,
            env=_env_pairs(raw.get("env", {}), f"workers[{index}].env"),
        )
        from .config import Die
        from .worker_sources import resolve_preference, resolve_selection

        try:
            requested, _ = resolve_selection(spec.github, spec.forgejo, spec.new_pr_forge)
            resolve_preference(requested, spec.prefer_forge)
        except Die as error:
            raise WorkersError(f"workers[{index}]: {error}") from None
        if spec.github_account is not None:
            try:
                validate_github_account(spec.github_account)
            except ValueError as e:
                raise WorkersError(f"workers[{index}].github_account: {e}") from None
        from .umbrellas import is_area_list, parse_area_list

        if is_area_list(spec.roadmap_only):
            try:
                parse_area_list(spec.roadmap_only)
            except Die as e:
                raise WorkersError(f"workers[{index}].roadmap_only: {e}") from None
        if spec.source is not None and (
            "roadmap" not in spec.only or not spec.roadmap_only or is_area_list(spec.roadmap_only)
        ):
            raise WorkersError(
                f"workers[{index}].source requires only to include roadmap and a single non-empty roadmap_only area"
            )
        if spec.goal and spec.roadmap_targets is not None:
            raise WorkersError(f"workers[{index}] goal and roadmap_targets are exclusive: a goal is a target list")
        if spec.goal_only and not spec.goal:
            raise WorkersError(f"workers[{index}].goal_only requires goal")
        if (spec.author_model or spec.author_effort) and spec.agent == "auto":
            raise WorkersError(f"workers[{index}] author_model/author_effort require an explicit agent")
        if spec.claude_billing not in ("subscription", "api"):
            raise WorkersError("claude_billing must be subscription or api")
        # Configuration is independent of the shell inspecting it. The child's inherited
        # environment is validated by resolve_pace/configure_api before it can spend.
        pacing = _pacing_environment(spec.as_dict(), inherited={})
        variables = ("TAUCETI_PACE", *(pace_env(provider) for provider in PACE_PROVIDERS))
        for variable in variables:
            _pace(pacing.get(variable), f"workers[{index}].env.{variable}")
        if spec.claude_billing == "api":
            paced = any(str(pacing.get(variable) or "").strip() for variable in variables)
            if spec.agent != "claude" or spec.ignore_quota or spec.auto_refresh or paced:
                raise WorkersError("Claude API workers require agent=claude and no subscription quota overrides")
        elif spec.budget or spec.anthropic_api_key_file:
            raise WorkersError("budget and anthropic_api_key_file require claude_billing=api")
        # The same static checks `tauceti work` applies, so `apply --check` rejects what a worker would.
        problem = security_audit_problem(
            spec.only,
            agent=spec.agent,
            author_override=bool(spec.author_model or spec.author_effort),
            api=spec.claude_billing == "api",
        )
        if problem:
            raise WorkersError(f"workers[{index}]: {problem}")
        return spec

    def as_dict(self) -> dict:
        value: dict = {"id": self.id, "enabled": self.enabled}
        if not self.github:
            value["github"] = False
        if self.forgejo:
            value["forgejo"] = True
        if self.new_pr_forge is not None:
            value["new_pr_forge"] = self.new_pr_forge
        if self.prefer_forge is not None:
            value["prefer_forge"] = self.prefer_forge
        if self.review_first:
            value["review_first"] = True
        if self.max_open_prs != MAX_OPEN_PRS:
            value["max_open_prs"] = self.max_open_prs
        if self.agent != "auto":
            value["agent"] = self.agent
        if self.only:
            value["only"] = list(self.only)
        if self.sandbox != "host":
            value["sandbox"] = self.sandbox
        if self.ignore_quota:
            value["ignore_quota"] = True
        if self.auto_refresh:
            value["auto_refresh"] = True
        if self.claude_billing != "subscription":
            value["claude_billing"] = self.claude_billing
        if self.budget:
            value["budget"] = True
        if self.anthropic_api_key_file:
            value["anthropic_api_key_file"] = self.anthropic_api_key_file
        if self.roadmap_only is not None:
            value["roadmap_only"] = self.roadmap_only
        if self.roadmap_skip:
            value["roadmap_skip"] = list(self.roadmap_skip)
        if self.roadmap_targets_fallback:
            value["roadmap_targets_fallback"] = True
        if self.all_roadmaps is not None:
            value["all_roadmaps"] = self.all_roadmaps
        if self.roadmap_extra_identities:
            value["roadmap_extra_identities"] = list(self.roadmap_extra_identities)
        if self.goal_only:
            value["goal_only"] = True
        if self.self_tested:
            value["self_tested"] = True
        if self.full_quality is not None:
            value["full_quality"] = self.full_quality
        if self.audits:
            value["audits"] = True
        if self.audits_per_day is not None:
            value["audits_per_day"] = self.audits_per_day
        if not self.respect_claims:
            value["respect_claims"] = False
        if self.progress_max_open is not None:
            value["progress_max_open"] = self.progress_max_open
        if self.progress_skip:
            value["progress_skip"] = list(self.progress_skip)
        if not self.reactions:
            value["reactions"] = False
        for name in (
            "github_account",
            "conf",
            "github_state_url",
            "github_state_token_file",
            "own_branches",
            "progress_strategy",
            "extra_roadmap_prompt",
            "source",
            "roadmap_targets",
            "goal",
            "author_model",
            "author_effort",
            "pace",
            "pace_claude",
            "pace_codex",
            "pace_agy",
        ):
            item = getattr(self, name)
            if item is not None:
                value[name] = item
        if self.stream:
            value["stream"] = True
        if self.isolate_home:
            value["isolate_home"] = True
        if self.restart != "always":
            value["restart"] = self.restart
        if self.env:
            value["env"] = dict(self.env)
        return value

    def fingerprint(self) -> str:
        import hashlib

        payload = json.dumps(self.as_dict(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode()).hexdigest()[:16]

    def recorded_fingerprints(self) -> frozenset[str]:
        """Every fingerprint under which a stopped record may hold this unchanged definition.

        Before `full_quality` became three-state, `false` was the default and was left out of the
        serialised definition. A record written then for a definition that says `full_quality = false`
        therefore carries the hash without the field. It is the same definition, so the terminal
        decision in that record (stopped under `never`, a clean exit under `on-failure`, a halt)
        still stands. A live worker is compared with `fingerprint()` alone, so that it is refreshed
        and its next round gets `--not-full-quality`.

        The older hash is also the current hash of the same definition with the field unset. The
        manager therefore uses this only for a record that predates SPEC_RECORD_VERSION and that it
        did not itself produce by draining the worker for replacement; see `run_manager`.
        """
        import hashlib

        current = self.fingerprint()
        if self.full_quality is not False:
            return frozenset({current})
        legacy = {key: value for key, value in self.as_dict().items() if key != "full_quality"}
        payload = json.dumps(legacy, sort_keys=True, separators=(",", ":"))
        return frozenset({current, hashlib.sha256(payload.encode()).hexdigest()[:16]})

    def work_argv(self) -> list[str]:
        argv = self_argv("work", "--loop", "--worker-id", self.id)
        if not self.github or self.forgejo:
            argv += ["--github" if self.github else "--no-github", "--forgejo" if self.forgejo else "--no-forgejo"]
        if self.new_pr_forge is not None:
            argv += ["--new-pr-forge", self.new_pr_forge]
        if self.prefer_forge is not None:
            argv += ["--prefer-forge", self.prefer_forge]
        if self.review_first:
            argv += ["--review-first"]
        if self.conf:
            argv += ["--conf", self.conf]
        argv += ["--max-open-prs", str(self.max_open_prs)]
        if self.claude_billing == "api":
            argv += ["--claude-billing", "api"]
        if self.budget:
            argv.append("--budget")
        if self.anthropic_api_key_file:
            argv += ["--anthropic-api-key-file", str(Path(self.anthropic_api_key_file).expanduser().resolve())]
        if self.only:
            argv += ["--only", ",".join(self.only)]
        if self.agent != "auto":
            argv += ["--agent", self.agent]
        if self.sandbox == "bubble":
            argv.append("--bubble")
        if self.ignore_quota:
            argv.append("--ignore-quota")
        if self.auto_refresh:
            argv.append("--auto-refresh")
        if self.roadmap_only is not None:
            argv += ["--roadmap-only", self.roadmap_only]
        if self.roadmap_skip:
            argv += ["--roadmap-skip", ",".join(self.roadmap_skip)]
        if self.all_roadmaps is not None:
            argv.append("--all-roadmaps" if self.all_roadmaps else "--no-all-roadmaps")
        if self.roadmap_extra_identities:
            argv += ["--roadmap-extra-identities", ",".join(self.roadmap_extra_identities)]
        if not self.respect_claims:
            argv.append("--ignore-claims")
        if self.progress_strategy is not None:
            argv += ["--progress-strategy", self.progress_strategy]
        if self.progress_max_open is not None:
            argv += ["--progress-max-open", str(self.progress_max_open)]
        if self.progress_skip:
            # One argument: an area list is operator text and must not read as a flag.
            argv.append(f"--progress-skip={','.join(self.progress_skip)}")
        if not self.reactions:
            argv.append("--no-reactions")
        for field, flag in (
            (self.github_account, "--github-account"),
            (self.github_state_url, "--github-state-url"),
            (self.github_state_token_file, "--github-state-token-file"),
            (self.roadmap_targets, "--roadmap-targets"),
            (self.goal, "--goal"),
            (self.source, "--source"),
            (self.author_model, "--author-model"),
            (self.author_effort, "--author-effort"),
            (self.pace, "--pace"),
            (self.pace_claude, "--pace-claude"),
            (self.pace_codex, "--pace-codex"),
            (self.pace_agy, "--pace-agy"),
        ):
            if field is not None:
                argv += [flag, field]
        if self.roadmap_targets_fallback:
            argv.append("--roadmap-targets-fallback")
        if self.goal is not None:
            argv.append("--goal-only" if self.goal_only else "--no-goal-only")
        if self.self_tested:
            argv.append("--self-tested")
        if self.full_quality is not None:
            argv.append("--full-quality" if self.full_quality else "--not-full-quality")
        if self.audits:
            argv.append("--audits")
        if self.audits_per_day is not None:
            argv += ["--audits-per-day", str(self.audits_per_day)]
        if self.extra_roadmap_prompt is not None:
            # One argument: free text may begin with `-`, which argparse would otherwise read as a flag.
            argv.append(f"--extra-roadmap-prompt={self.extra_roadmap_prompt}")
        if self.own_branches is not None:
            # One argument, for the same reason: a pattern such as `-alpha$` begins with `-`.
            argv.append(f"--own-branches={self.own_branches}")
        if self.stream:
            argv.append("--stream")
        if self.isolate_home:
            argv.append("--isolate-home")
        return argv


def load_worker_specs(path: Path) -> list[WorkerSpec]:
    try:
        with path.open("rb") as src:
            raw = tomllib.load(src)
    except FileNotFoundError:
        raise WorkersError(f"configuration does not exist: {path}") from None
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise WorkersError(f"cannot read {path}: {exc}") from None
    if not isinstance(raw, dict):
        raise WorkersError(f"{path} must contain a TOML table")
    unknown = sorted(set(raw) - {"version", "workers"})
    if unknown:
        raise WorkersError(f"unknown top-level field(s): {', '.join(unknown)}")
    if raw.get("version") != CONFIG_VERSION:
        raise WorkersError(f"version must be {CONFIG_VERSION}")
    workers = raw.get("workers", [])
    if not isinstance(workers, list):
        raise WorkersError("workers must be an array of tables")
    specs = [WorkerSpec.from_dict(item, index) for index, item in enumerate(workers)]
    seen: set[str] = set()
    duplicate = next((spec.id for spec in specs if spec.id in seen or seen.add(spec.id)), None)
    if duplicate:
        raise WorkersError(f"duplicate worker id: {duplicate}")
    return specs


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(_toml_value(key) + " = " + _toml_value(item) for key, item in value.items()) + " }"
    raise WorkersError(f"cannot encode TOML value of type {type(value).__name__}")


@contextlib.contextmanager
def _config_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _write_worker_specs(path: Path, specs: list[WorkerSpec]) -> None:
    lines = ["# Managed by `tauceti workers`; edit while the manager is running and it will reconcile.", "version = 1"]
    for spec in specs:
        lines += ["", "[[workers]]"]
        for key, value in spec.as_dict().items():
            lines.append(f"{key} = {_toml_value(value)}")
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(lines) + "\n"
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("w") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def save_worker_specs(path: Path, specs: list[WorkerSpec]) -> None:
    """Atomically replace the desired state.

    CLI/TUI read-modify-write operations hold the same sibling lock across their read. Direct
    callers get an atomic, serialized full-generation replacement here.
    """
    with _config_lock(path):
        _write_worker_specs(path, specs)


def next_worker_id(specs: list[WorkerSpec]) -> str:
    used = {spec.id for spec in specs}
    for number in range(1, 1000):
        candidate = f"worker{number}"
        if candidate not in used:
            return candidate
    raise WorkersError("no free workerN id below worker1000")


def status_path(worker_id: str, state_dir: Path | None = None) -> Path:
    return (state_dir or workers_state_dir()) / f"{worker_id}.json"


def status_ids(state_dir: Path | None = None) -> set[str]:
    """Worker ids with a status file; the host policy files beside them are not workers."""
    try:
        paths = (state_dir or workers_state_dir()).glob("*.json")
        return {path.stem for path in paths} - HOST_POLICY_IDS
    except OSError:
        return set()


def runner_socket(worker_id: str, runtime_dir: Path | None = None) -> Path:
    return (runtime_dir or workers_runtime_dir()) / f"w-{worker_id}.sock"


def manager_socket(runtime_dir: Path | None = None) -> Path:
    return (runtime_dir or workers_runtime_dir()) / "manager.sock"


def _socket_request(path: Path, request: dict, timeout: float = 1.0) -> dict | None:
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(timeout)
    try:
        client.connect(str(path))
        client.sendall(json.dumps(request).encode() + b"\n")
        chunks = bytearray()
        while b"\n" not in chunks and len(chunks) < 1_000_000:
            data = client.recv(65536)
            if not data:
                break
            chunks.extend(data)
        if not chunks:
            return None
        value = json.loads(bytes(chunks).split(b"\n", 1)[0])
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None
    finally:
        client.close()


def manager_request(action: str, **fields) -> dict | None:
    return _socket_request(manager_socket(), {"action": action, **fields})


def _lock_is_held(path: Path) -> bool:
    """Return whether another process owns an advisory lock, without trusting a stored PID."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(lock, fcntl.LOCK_UN)
        return False


def runner_status(worker_id: str, state_dir: Path | None = None, runtime_dir: Path | None = None) -> dict:
    live = _socket_request(runner_socket(worker_id, runtime_dir), {"action": "status"}, timeout=0.15)
    if live is not None:
        live["alive"] = True
        return live
    value = read_json(status_path(worker_id, state_dir))
    # A wrapper keeps this lock through its graceful child teardown. Its control socket may be
    # temporarily busy, but the lock still proves that a runner owns the slot.
    value["alive"] = _lock_is_held((runtime_dir or workers_runtime_dir()) / f"w-{worker_id}.lock")
    return value


def worker_snapshots(specs: list[WorkerSpec] | None = None, config: Path | None = None) -> list[dict]:
    specs = load_worker_specs(config or default_workers_config()) if specs is None else specs
    wanted = {spec.id: spec for spec in specs}
    ids = set(wanted)
    state = workers_state_dir()
    ids.update(status_ids(state))
    snapshots: list[dict] = []
    for wid in sorted(ids):
        spec = wanted.get(wid)
        actual = runner_status(wid)
        alive = bool(actual.get("alive"))
        desired = "running" if spec and spec.enabled else "stopped"
        if alive:
            state_name = str(actual.get("state") or "running")
            if spec is None or not spec.enabled:
                state_name = "stopping"
            elif actual.get("spec_hash") != spec.fingerprint():
                state_name = "restarting"
        elif spec and spec.enabled:
            state_name = "missing" if not actual else str(actual.get("state") or "stale")
        else:
            state_name = str(actual.get("state") or "stopped")
        snapshots.append(
            {
                **actual,
                "id": wid,
                "desired": desired,
                "actual": state_name,
                "alive": alive,
                "enabled": bool(spec and spec.enabled),
                "actual_spec_hash": actual.get("spec_hash"),
                "spec_hash": spec.fingerprint() if spec else None,
                "spec": spec.as_dict() if spec else None,
                "agent": spec.agent if spec else actual.get("agent"),
                "only": list(spec.only) if spec else actual.get("only", []),
                "sandbox": spec.sandbox if spec else actual.get("sandbox"),
            }
        )
    return snapshots


def _encode_spec(spec: WorkerSpec) -> str:
    raw = json.dumps(spec.as_dict(), separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_spec(raw: str) -> WorkerSpec:
    try:
        data = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
        value = json.loads(data)
    except (ValueError, UnicodeDecodeError) as exc:
        raise WorkersError(f"invalid managed worker specification: {exc}") from None
    return WorkerSpec.from_dict(value, 0)


def _bind_socket(path: Path) -> socket.socket:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    path.chmod(0o600)
    server.listen(8)
    server.setblocking(False)
    return server


def _serve_one(server: socket.socket, handler) -> None:
    try:
        conn, _ = server.accept()
    except BlockingIOError:
        return
    with conn:
        conn.settimeout(0.5)
        try:
            request = json.loads(conn.recv(65536).split(b"\n", 1)[0])
            response = handler(request if isinstance(request, dict) else {})
        except (OSError, ValueError) as exc:
            response = {"ok": False, "error": str(exc)}
        try:
            conn.sendall(json.dumps(response).encode() + b"\n")
        except OSError:
            pass


def raise_oom_score(env=None, path=Path("/proc/self/oom_score_adj")) -> None:
    """Apply TAUCETI_WORKER_OOM_SCORE_ADJ before the wrapper starts any child.

    A supervisor can then keep a low score itself while its expendable workers
    remain preferred kernel OOM victims. Only raises: an unprivileged process
    cannot lower its score, and a supervisor's own higher score is kept.
    """
    raw = (os.environ if env is None else env).get("TAUCETI_WORKER_OOM_SCORE_ADJ")
    if not raw:
        return
    try:
        wanted = int(raw)
        if -1000 <= wanted <= 1000 and wanted > int(path.read_text()):
            path.write_text(f"{wanted}\n")
    except (OSError, ValueError):
        pass


def worker_env(spec: WorkerSpec) -> dict[str, str]:
    """The environment a managed worker runs in, before the manager's own reserved variables."""
    # Per-worker configuration goes UNDER self_env, not over it: self_env derives PYTHONPATH
    # and the CA bundle from what it is given, so a configured NIX_SSL_CERT_FILE takes part in
    # that discovery while the PYTHONPATH the child needs to import itself is still prepended
    # rather than replaced.
    env = self_env(unselected_github_env({**unselected_github_env(), **dict(spec.env)}))
    # A new managed worker starts a new configuration lifetime. Its round
    # children inherit the snapshot created by that worker, not the manager's.
    env.pop("TAUCETI_CONF_SNAPSHOT", None)
    env.pop("TAUCETI_CONF_SOURCE", None)
    if spec.conf:
        env["TAUCETI_CONF"] = spec.conf
    else:
        from tauceti_tools.project import active

        if active():
            for key in active().qualified_environment():
                env.pop(key, None)
        env.pop("TAUCETI_CONF", None)
    return env


def clear_worker_halt(config: Path, wid: str) -> int:
    """Clear the record this worker reported halting on, else run `work --clear-halt` as the worker."""
    spec = next((spec for spec in load_worker_specs(config) if spec.id == wid), None)
    if spec is None:
        raise WorkersError(f"unknown worker: {wid}")
    # The worker resolves its data root from the manager's launch environment, which this caller
    # may not share; the path it published is the record that stopped it, when the runner that
    # published it was launched from this configuration (state directories can be shared). It stays
    # the destination once cleared: this caller's environment may resolve another worker's record.
    status = runner_status(wid)
    reported = status.get("halt_file")
    if isinstance(reported, str) and status.get("workers_config") == str(Path(config).expanduser().resolve()):
        path = Path(reported)
        if path.is_absolute() and path.name == "halt.json" and path.parent.name == wid:
            from .identity import clear_halt

            return clear_halt(path)
    argv = self_argv("work", "--worker-id", spec.id, *(["--conf", spec.conf] if spec.conf else []), "--clear-halt")
    return subprocess.run(argv, cwd=HERE, env=worker_env(spec), check=False).returncode


def cmd_managed_runner(args) -> int:
    raise_oom_score()
    spec = _decode_spec(args.spec)
    state_dir = Path(args.state_dir)
    runtime_dir = Path(args.runtime_dir)
    state = status_path(spec.id, state_dir)
    sock_path = runner_socket(spec.id, runtime_dir)
    lock_path = runtime_dir / f"w-{spec.id}.lock"
    runtime_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with lock_path.open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 73
        isolation = worker_scopes.enter(spec.id, runtime_dir)
        server = _bind_socket(sock_path)
        stopping = False
        draining = False
        child: subprocess.Popen | None = None
        parent_pipe_read: int | None = None
        parent_pipe_write: int | None = None
        started = time.time()
        prior = read_json(state)
        publisher = StatusPublisher(state)
        restart_count = int(prior.get("restart_count", 0)) + 1 if prior.get("spec_hash") == spec.fingerprint() else 0
        log_dir = state_dir / "logs" / spec.id
        log_path = log_dir / f"work-{time.strftime('%Y%m%d-%H%M%S')}.log"

        def stop(_signum=None, _frame=None) -> None:
            nonlocal stopping
            stopping = True

        old_term = signal.signal(signal.SIGTERM, stop)
        old_int = signal.signal(signal.SIGINT, stop)
        try:
            # The manager's own variables are assigned last and are reserved, so nothing in the
            # worker's configuration can shadow them.
            env = worker_env(spec)
            env[STATUS_ENV] = str(state)
            env["TAUCETI_MANAGED"] = "1"
            # stderr is already the durable console log; suppress the second log() copy.
            env["TAUCETI_LOG_FILE"] = os.devnull
            try:
                log_dir.mkdir(parents=True, exist_ok=True)
                logf = log_path.open("ab", buffering=0)
                env["TAUCETI_CONSOLE_LOG_FILE"] = str(log_path.resolve())
                env["TAUCETI_CONSOLE_LOG_DAY"] = time.strftime("%Y%m%d")
                env["TAUCETI_WORKERS_STATE_DIR"] = str(state_dir.resolve())
            except OSError:
                logf = sys.stderr  # Retain console/journal output if file logging fails.
            publisher.update(
                id=spec.id,
                state="starting",
                alive=True,
                managed=True,
                wrapper_pid=os.getpid(),
                child_pid=None,
                process_group=None,
                instance=uuid.uuid4().hex,
                spec_hash=spec.fingerprint(),
                spec_record_version=SPEC_RECORD_VERSION,
                applied_spec=spec.as_dict(),
                max_open_prs=spec.max_open_prs,
                pending_read_policy=None,
                drain_requested_at=None,
                agent=spec.agent,
                github_account=spec.github_account,
                only=list(spec.only),
                sandbox=spec.sandbox,
                pace_curves=effective_pace_specs(_pacing_environment(spec.as_dict(), env)),
                log_file=str(log_path) if logf is not sys.stderr else None,
                started_at=started,
                heartbeat_at=time.time(),
                activity_at=started,
                restart_count=restart_count,
                exit_code=None,
                stopped_at=None,
                halt_reason=None,
                halt_file=None,
                workers_config=getattr(args, "config", None),
                **isolation,
            )
            test_command = os.environ.get("TAUCETI_MANAGER_TEST_COMMAND")
            child_argv = shlex.split(test_command) if test_command else spec.work_argv()
            parent_pipe_read, parent_pipe_write = os.pipe()
            os.set_inheritable(parent_pipe_read, True)
            os.set_inheritable(parent_pipe_write, False)
            env["TAUCETI_PARENT_PIPE_FD"] = str(parent_pipe_read)
            child = subprocess.Popen(
                child_argv,
                cwd=HERE,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=logf,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                pass_fds=(parent_pipe_read,),
            )
            if logf is not sys.stderr:
                logf.close()  # Only the loop owns the stream now; rotation can release the old inode.
            os.close(parent_pipe_read)
            parent_pipe_read = None
            publisher.update(child_pid=child.pid, process_group=child.pid)

            def request(req: dict) -> dict:
                nonlocal stopping, draining
                action = req.get("action")
                if action == "status":
                    return publisher.snapshot()
                if action == "stop":
                    stopping = True
                    return {"ok": True}
                if action == "drain":
                    # Graceful restart: the loop finishes a round in flight, then exits; between
                    # rounds it exits at once. A driver that has not yet installed its handler is
                    # still starting up and simply exits on the signal's default action.
                    if not draining:
                        draining = True
                        publisher.update(drain_requested_at=time.time())
                        with contextlib.suppress(ProcessLookupError):
                            os.kill(child.pid, DRAIN_SIGNAL)
                    return {"ok": True}
                return {"ok": False, "error": f"unknown action: {action}"}

            last_heartbeat = 0.0
            while child.poll() is None and not stopping:
                ready, _, _ = select.select([server], [], [], 0.5)
                if ready:
                    _serve_one(server, request)
                if time.monotonic() - last_heartbeat >= 2:
                    publisher.update(alive=True, heartbeat_at=time.time(), child_pid=child.pid)
                    last_heartbeat = time.monotonic()
            if stopping and child.poll() is None:
                publisher.update(state="stopping", activity_at=time.time())
                signal_group(child.pid, signal.SIGTERM)
                deadline = time.monotonic() + 20
                while child.poll() is None and time.monotonic() < deadline:
                    ready, _, _ = select.select([server], [], [], 0.2)
                    if ready:
                        _serve_one(server, request)
                if child.poll() is None:
                    signal_group(child.pid, signal.SIGKILL)
                    child.wait()
            rc = child.wait()
            stopping = stopping or draining
            final = "stopped" if stopping else "exited" if rc == 0 else "halted" if rc == EX_HALTED else "failed"
            publisher.update(
                timeout=1,
                state=final,
                alive=False,
                heartbeat_at=time.time(),
                child_pid=None,
                exit_code=rc,
                stopped_at=time.time(),
            )
            return 0 if stopping else rc
        finally:
            signal.signal(signal.SIGTERM, old_term)
            signal.signal(signal.SIGINT, old_int)
            server.close()
            try:
                sock_path.unlink()
            except FileNotFoundError:
                pass
            if child is not None and child.poll() is None:
                signal_group(child.pid, signal.SIGTERM)
            for fd in (parent_pipe_read, parent_pipe_write):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass


def _stop_runner(worker_id: str, runtime_dir: Path | None = None) -> bool:
    response = _socket_request(runner_socket(worker_id, runtime_dir), {"action": "stop"})
    return bool(response and response.get("ok"))


# Version of the status record's `spec_hash`. Records without it were written when `full_quality =
# false` was left out of the serialised definition; see WorkerSpec.recorded_fingerprints.
SPEC_RECORD_VERSION = 2


def _drain_runner(worker_id: str, runtime_dir: Path | None = None) -> bool:
    """Ask a wrapper to let its worker finish the current round and then exit.

    False when the wrapper is unreachable or predates graceful restarts (it answers "unknown
    action"); the caller then falls back to stopping it only while it is between rounds."""
    response = _socket_request(runner_socket(worker_id, runtime_dir), {"action": "drain"})
    return bool(response and response.get("ok"))


def _launch_runner(
    spec: WorkerSpec, state_dir: Path, runtime_dir: Path, config: Path | None = None
) -> subprocess.Popen:
    return subprocess.Popen(
        self_argv(
            "_managed-run",
            "--spec",
            _encode_spec(spec),
            "--state-dir",
            state_dir,
            "--runtime-dir",
            runtime_dir,
            *(("--config", Path(config).expanduser().resolve()) if config else ()),
        ),
        cwd=HERE,
        env=self_env(unselected_github_env()),
        stdin=subprocess.DEVNULL,
        stdout=None,
        stderr=None,
    )


def _detached_usage_supervisor(pid: int) -> bool:
    """Recognize the registered supervisor that survives worker process-group teardown."""
    from .usage_lifecycle import identity

    try:
        process = Path(f"/proc/{pid}")
        argv = (process / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
        if len(argv) != 4 or argv[1:3] != [b"-m", b"tauceti_worker.usage_supervisor"]:
            return False
        directory = process / "cwd" / os.fsdecode(argv[3])
        owner = read_json(directory / "usage-supervisor.json").get("owner")
        return owner == identity(pid) and os.getsid(pid) == pid and os.getpgid(pid) == pid
    except (OSError, ValueError, IndexError):
        return False


def _defer_read_policy_reload(spec: WorkerSpec, live: dict) -> bool:
    """These read-policy edits can wait for a round boundary instead of killing paid work."""
    applied = live.get("applied_spec")
    if not isinstance(applied, dict):
        # Older runners persisted only a hash. Recognize the default read policy by its
        # actual fingerprint; unknown generations are deferred conservatively.
        previous = dataclasses.replace(
            spec, max_open_prs=MAX_OPEN_PRS, github_state_url=None, github_state_token_file=None
        )
        if previous.fingerprint() != live.get("spec_hash"):
            # No trustworthy previous definition: use the same conservative idle/child checks.
            applied = spec.as_dict()
        else:
            applied = previous.as_dict()
    old = dict(applied)
    desired = spec.as_dict()
    for field in (
        "max_open_prs",
        "github_state_url",
        "github_state_token_file",
        "self_tested",
        "full_quality",
        "audits",
        "audits_per_day",
        "all_roadmaps",
        "github",
        "forgejo",
        "new_pr_forge",
    ):
        old.pop(field, None)
        desired.pop(field, None)
    if old != desired:
        return False
    return not _between_rounds(live)


def _between_rounds(live: dict) -> bool:
    """Whether a worker is visibly sleeping between rounds, with no round child and none imminent."""
    if live.get("state") not in (
        "idle",
        "backoff",
        "waiting-github",
        "waiting-auth",
        "waiting-budget",
        "waiting-quota",
    ):
        return False
    if (live.get("next_action_at") or 0) - time.time() < 15:
        return False
    pid = live.get("child_pid")
    if sys.platform == "linux" and isinstance(pid, int):
        try:
            children = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
            return not any(not _detached_usage_supervisor(int(child)) for child in children)
        except OSError:
            return False
    return True


def run_manager(config: Path, interval: float = DEFAULT_INTERVAL) -> int:
    runtime_dir = workers_runtime_dir()
    state_dir = workers_state_dir()
    runtime_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = runtime_dir / "manager.lock"
    with lock_path.open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            workers_die("another worker manager is already running")
        rotate_log(workers_state_dir() / "manager.log")
        pointer = manager_pointer(config)
        try:
            atomic_json(
                pointer,
                {"pid": os.getpid(), "runtime_dir": str(runtime_dir.resolve()), "state_dir": str(state_dir.resolve())},
            )
        except OSError as exc:
            print(f"tauceti workers: cannot record manager location {pointer}: {exc}", file=sys.stderr)
        from .activity import root as activity_root
        from .retention import install_timer

        if read_json(activity_root() / "cleanup-service.json").get("installed"):
            try:
                install_timer()
            except Exception as error:
                print(f"warning: cleanup unit refresh deferred: {error}", file=sys.stderr)
        server_path = manager_socket(runtime_dir)
        server = _bind_socket(server_path)
        exiting = False
        stop_workers = False
        restart_ids: set[str] = set()
        # Monotonic deadline after which a graceful restart falls back to stopping the worker.
        # Absent means wait for the round to finish, however long (ROUND_TIMEOUT still bounds it).
        restart_deadlines: dict[str, float] = {}
        enable_ids: set[str] = set()
        children: dict[str, subprocess.Popen] = {}
        child_generations: dict[str, str] = {}
        exit_outcomes: dict[str, tuple[str, int]] = {}
        launch_failures: dict[str, tuple[str, int, float]] = {}
        stopping_workers: dict[str, float] = {}
        # Workers this manager is stopping because their definition changed. Their stopped record
        # is not a terminal decision: the replacement must launch whatever the restart policy.
        replacing: set[str] = set()
        observed_workers: dict[str, dict] = {}
        scopes = worker_scopes.Scopes(runtime_dir)
        last_good: list[WorkerSpec] | None = None
        last_error: str | None = None

        def stop(signum=None, frame=None) -> None:
            nonlocal exiting, stop_workers
            exiting = True
            # Fleet's manager service is replaceable independently of its scopes.
            # Explicit shutdown RPC still selects whether workers should stop.
            stop_workers = stop_workers or not worker_scopes.enabled()

        def unreported_exit(wid: str, fingerprint: str) -> None:
            previous = launch_failures.get(wid)
            failures = previous[1] + 1 if previous and previous[0] == fingerprint else 1
            delay = min(5 * (2 ** min(failures - 1, 6)), 300)
            launch_failures[wid] = (fingerprint, failures, time.time() + delay)
            print(
                f"tauceti workers: wrapper {wid} exited before publishing terminal state; failure backoff {delay}s",
                file=sys.stderr,
            )

        old_term = signal.signal(signal.SIGTERM, stop)
        old_int = signal.signal(signal.SIGINT, stop)

        def handle(req: dict) -> dict:
            nonlocal exiting, stop_workers
            action = req.get("action")
            if action in ("ping", "apply"):
                return {
                    "ok": True,
                    "pid": os.getpid(),
                    "config": str(config),
                    "error": last_error,
                    "self_tested": 1,
                    "source_selection": 1,
                    "prefer_forge": 1,
                    "review_first": 1,
                    "graceful_restart": 1,
                    "roadmap_targets": 1,
                    "roadmap_targets_fallback": 1,
                    "goal": 1,
                    "targets_inspect": 1,
                    "targets_format": 2,
                }
            if action == "restart":
                wid = req.get("id")
                if not isinstance(wid, str):
                    return {"ok": False, "error": "restart requires id"}
                timeout = req.get("timeout")
                if timeout is not None and (
                    isinstance(timeout, bool)
                    or not isinstance(timeout, (int, float))
                    or not math.isfinite(timeout)
                    or timeout < 0
                ):
                    return {"ok": False, "error": "restart timeout must be a non-negative number of seconds"}
                restart_ids.add(wid)
                if timeout is not None:
                    deadline = time.monotonic() + timeout
                    restart_deadlines[wid] = min(deadline, restart_deadlines.get(wid, deadline))
                launch_failures.pop(wid, None)
                return {"ok": True}
            if action == "enable":
                wid = req.get("id")
                if not isinstance(wid, str):
                    return {"ok": False, "error": "enable requires id"}
                enable_ids.add(wid)
                exit_outcomes.pop(wid, None)
                launch_failures.pop(wid, None)
                return {"ok": True}
            if action == "shutdown":
                exiting = True
                stop_workers = bool(req.get("stop_workers"))
                return {"ok": True}
            return {"ok": False, "error": f"unknown action: {action}"}

        print(f"tauceti workers: managing {config} every {interval:g}s", flush=True)
        from .activity import start_collector

        activity_stopping = start_collector(config)
        try:
            while not exiting:
                try:
                    specs = load_worker_specs(config)
                    last_good = specs
                    last_error = None
                except WorkersError as exc:
                    specs = last_good or []
                    error = str(exc)
                    if error != last_error:
                        print(
                            f"tauceti workers: invalid configuration; keeping last good generation: {error}",
                            file=sys.stderr,
                        )
                    last_error = error
                    # On a fresh manager start there is no last-known-good generation to reconcile.
                    # Leave any surviving managed workers alone until the operator fixes the file.
                    if last_good is None:
                        ready, _, _ = select.select([server], [], [], max(0.1, interval))
                        if ready:
                            _serve_one(server, handle)
                        continue
                wanted = {spec.id: spec for spec in specs}
                for wid, process in list(children.items()):
                    if process.poll() is not None:
                        children.pop(wid, None)
                        generation = child_generations.pop(wid)
                        exit_outcomes[wid] = (generation, process.returncode)
                        status = read_json(status_path(wid, state_dir))
                        terminal = (
                            status.get("wrapper_pid") == process.pid
                            and not status.get("alive")
                            and status.get("stopped_at") is not None
                        )
                        if not terminal and process.returncode != 0:
                            spec = wanted.get(wid)
                            fingerprint = spec.fingerprint() if spec else "removed"
                            unreported_exit(wid, fingerprint)
                known_ids = set(wanted)
                known_ids.update(status_ids(state_dir))
                scopes.cleanup_unknown(known_ids)
                for wid in sorted(known_ids):
                    # Reconciliation can outlast the control client's deadline on
                    # busy hosts. Serve commands between workers, not only once
                    # after scanning the whole fleet.
                    ready, _, _ = select.select([server], [], [], 0)
                    if ready:
                        _serve_one(server, handle)
                    if exiting:
                        break
                    spec = wanted.get(wid)
                    live = runner_status(wid, state_dir, runtime_dir)
                    is_live = bool(live.get("alive"))
                    observed = observed_workers.pop(wid, None)
                    if is_live:
                        observed_workers[wid] = {**(observed or {}), **live}
                    if not is_live:
                        stopping_workers.pop(wid, None)
                        if wid not in children:
                            scopes.cleanup(wid)
                    should_run = bool(spec and spec.enabled)
                    if is_live or not should_run:
                        enable_ids.discard(wid)
                    changed = bool(is_live and spec and live.get("spec_hash") != spec.fingerprint())
                    if changed and should_run and wid not in restart_ids and _defer_read_policy_reload(spec, live):
                        StatusPublisher(status_path(wid, state_dir)).update(pending_read_policy=spec.fingerprint())
                        continue
                    if (
                        is_live
                        and not changed
                        and int(live.get("restart_count", 0))
                        and time.time() - float(live.get("started_at") or time.time()) >= 300
                    ):
                        StatusPublisher(status_path(wid, state_dir)).update(restart_count=0)
                        launch_failures.pop(wid, None)
                    if not should_run:
                        replacing.discard(wid)
                    elif is_live and changed:
                        replacing.add(wid)
                    if is_live and (not should_run or changed or wid in restart_ids):
                        # Rounds are all-or-nothing: a restart (explicit, or for a changed definition)
                        # waits for the round in flight unless its optional deadline has passed.
                        # Disabling or removing a worker still stops it at once.
                        deadline = restart_deadlines.get(wid)
                        if should_run and (deadline is None or time.monotonic() < deadline):
                            if _drain_runner(wid, runtime_dir) or not _between_rounds(live):
                                continue
                        _stop_runner(wid, runtime_dir)
                        began = stopping_workers.setdefault(wid, time.monotonic())
                        if time.monotonic() - began >= 25:
                            scopes.cleanup(wid, force=True)
                        continue
                    stopping_workers.pop(wid, None)
                    if is_live or not should_run or wid in children:
                        if not is_live and spec is None and live.get("managed"):
                            for stale in (
                                status_path(wid, state_dir),
                                status_path(wid, state_dir).with_suffix(".json.lock"),
                            ):
                                try:
                                    stale.unlink()
                                except FileNotFoundError:
                                    pass
                        continue
                    prior = read_json(status_path(wid, state_dir))
                    if observed and (
                        prior.get("wrapper_pid") != observed.get("wrapper_pid") or prior.get("stopped_at") is None
                    ):
                        prior = observed
                    forced = wid in restart_ids or wid in enable_ids
                    # A stopped record written before `full_quality = false` was serialised names the
                    # same definition under its older hash; see WorkerSpec.recorded_fingerprints.
                    recorded = prior.get("spec_hash") == spec.fingerprint() or (
                        wid not in replacing
                        and prior.get("spec_record_version") is None
                        and prior.get("spec_hash") in spec.recorded_fingerprints()
                    )
                    # Adopted wrappers are not Popen children. A missing terminal
                    # receipt must still honor their restart policy and backoff.
                    if (
                        wid not in exit_outcomes
                        and prior.get("wrapper_pid")
                        and prior.get("spec_hash") == spec.fingerprint()
                        and prior.get("stopped_at") is None
                    ):
                        exit_outcomes[wid] = (spec.fingerprint(), 1)
                        unreported_exit(wid, spec.fingerprint())
                    outcome = exit_outcomes.get(wid)
                    if not forced and outcome and outcome[0] == spec.fingerprint():
                        if spec.restart == "never" or spec.restart == "on-failure" and outcome[1] == 0:
                            continue  # Parent-observed exits remain authoritative if reporting fails.
                    # A halted worker waits for a person under every restart policy. Only an explicit
                    # restart, a re-enable or a changed definition launches it again.
                    if not forced and (
                        outcome[1] == EX_HALTED
                        if outcome and outcome[0] == spec.fingerprint()
                        else recorded and prior.get("exit_code") == EX_HALTED
                    ):
                        continue
                    if (
                        not forced
                        and not (outcome and outcome[0] == spec.fingerprint())
                        and spec.restart == "never"
                        and recorded
                        and prior.get("stopped_at")
                    ):
                        continue
                    # As for `never` above, a clean exit is only terminal for the generation that
                    # produced it: editing the definition (env, model, phases) must launch the new one,
                    # which is what "the manager restarts an enabled worker when any field changes"
                    # promises. Without the fingerprint test, an `on-failure` worker that exited 0
                    # could never be reconfigured without an explicit restart.
                    if (
                        not forced
                        and not (outcome and outcome[0] == spec.fingerprint())
                        and spec.restart == "on-failure"
                        and recorded
                        and prior.get("exit_code") == 0
                    ):
                        continue
                    failures = int(prior.get("restart_count", 0))
                    delay = min(5 * (2 ** min(failures, 6)), 300) if prior.get("state") == "failed" else 0
                    manager_failure = launch_failures.get(wid)
                    manager_retry_at = (
                        manager_failure[2] if manager_failure and manager_failure[0] == spec.fingerprint() else 0
                    )
                    if manager_retry_at > time.time() or (
                        not forced and float(prior.get("stopped_at") or 0) + delay > time.time()
                    ):
                        continue
                    try:
                        children[wid] = _launch_runner(spec, state_dir, runtime_dir, config)
                    except OSError as exc:
                        print(f"tauceti workers: cannot launch {wid}: {exc}", file=sys.stderr)
                        unreported_exit(wid, spec.fingerprint())
                        continue
                    child_generations[wid] = spec.fingerprint()
                    replacing.discard(wid)
                    exit_outcomes.pop(wid, None)
                    restart_ids.discard(wid)
                    restart_deadlines.pop(wid, None)
                    enable_ids.discard(wid)
                ready, _, _ = select.select([server], [], [], max(0.1, interval))
                if ready:
                    _serve_one(server, handle)
            if stop_workers:
                # A wrapper this manager launched may not have taken its lock yet, so it does not
                # count as alive; it is waited for until its process exits.
                launched = {wid: process for wid, process in children.items() if process.poll() is None}
                live_ids = sorted(
                    {item["id"] for item in worker_snapshots(last_good or []) if item.get("alive")} | set(launched)
                )

                def running(wid: str) -> bool:
                    process = launched.get(wid)
                    if process is not None and process.poll() is None:
                        return True
                    return bool(runner_status(wid, state_dir, runtime_dir).get("alive"))

                # A wrapper counts as alive once it holds its lock, but it binds its control socket
                # only afterwards: a stop sent in between finds no socket and is lost. Repeat the
                # stop until each wrapper acknowledges it (a repeat is harmless) or has exited.
                unacknowledged = set(live_ids)
                deadline = time.monotonic() + 25
                while True:
                    still_running = {wid for wid in live_ids if running(wid)}
                    unacknowledged &= still_running
                    unacknowledged = {
                        wid
                        for wid in unacknowledged
                        if time.monotonic() >= deadline or not _stop_runner(wid, runtime_dir)
                    }
                    if not still_running or time.monotonic() >= deadline:
                        break
                    time.sleep(0.1)
                for wid in live_ids:
                    scopes.cleanup(wid, force=True)
            return 0
        finally:
            activity_stopping.set()
            signal.signal(signal.SIGTERM, old_term)
            signal.signal(signal.SIGINT, old_int)
            server.close()
            try:
                server_path.unlink()
            except FileNotFoundError:
                pass
            if read_json(pointer).get("pid") == os.getpid():
                try:
                    pointer.unlink()
                except FileNotFoundError:
                    pass


def manager_pointer(config: Path) -> Path:
    """Where a running manager records which directories it uses for `config`."""
    config = config.expanduser().resolve()
    return config.with_name(config.name + ".manager.json")


def _live_manager_pointer(config: Path) -> dict | None:
    """The recorded manager for `config`, if it is still running and holds its lock."""
    value = read_json(manager_pointer(config))
    try:
        pid = int(value.get("pid"))
        runtime = Path(str(value["runtime_dir"]))
        state = Path(str(value["state_dir"]))
    except (KeyError, TypeError, ValueError):
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass
    if not _lock_is_held(runtime / "manager.lock"):
        return None
    return {"pid": pid, "runtime_dir": runtime, "state_dir": state}


def adopt_manager_dirs(config: Path) -> None:
    """Use the directories of the manager already running for `config`.

    The runtime and state directories otherwise come from the caller's environment, so a command
    run without the service's TAUCETI_RUNTIME_DIR / TAUCETI_WORKERS_STATE_DIR would look for a
    manager in the wrong place, find none, and `ensure_manager` would start a second one over the
    same configuration: a duplicate copy of every worker. Unset variables are filled from the
    running manager; variables that name different directories are refused.
    """
    live = _live_manager_pointer(config)
    if live is None:
        return
    for var, key in (("TAUCETI_RUNTIME_DIR", "runtime_dir"), ("TAUCETI_WORKERS_STATE_DIR", "state_dir")):
        wanted = live[key]
        current = os.environ.get(var)
        if not current:
            os.environ[var] = str(wanted)
        elif Path(current).expanduser().resolve() != wanted.resolve():
            raise WorkersError(
                f"{config} is managed by manager pid {live['pid']} using {var}={wanted}; "
                f"refusing to act with {var}={current}, which would start a second manager"
            )


def _manager_lock_held() -> bool:
    return _lock_is_held(workers_runtime_dir() / "manager.lock")


def _check_manager_config(reply: dict, config: Path) -> None:
    active = Path(str(reply.get("config", ""))).expanduser().resolve()
    if active != config.resolve():
        raise WorkersError(f"manager already uses {active}, not {config}")


def ensure_manager(config: Path) -> bool:
    """Return only after the requested manager is demonstrably accepting control requests."""
    config = config.expanduser().resolve()
    spawned: subprocess.Popen | None = None
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        online = manager_request("ping")
        if online:
            _check_manager_config(online, config)
            manager_request("apply")
            return spawned is not None
        if not _manager_lock_held():
            if spawned is not None and spawned.poll() is not None:
                raise WorkersError(f"worker manager exited during startup with status {spawned.returncode}")
            if spawned is None:
                state = workers_state_dir()
                state.mkdir(parents=True, exist_ok=True)
                log = (state / "manager.log").open("ab", buffering=0)
                try:
                    spawned = subprocess.Popen(
                        self_argv("workers", "--config", config, "manager"),
                        cwd=HERE,
                        env=self_env(unselected_github_env()),
                        stdin=subprocess.DEVNULL,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
                finally:
                    log.close()
        time.sleep(0.1)
    raise WorkersError("worker manager did not become responsive within 35 seconds")


def wait_manager_stopped(timeout: float = 35) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _manager_lock_held():
            return
        time.sleep(0.1)
    raise WorkersError(f"worker manager did not stop within {timeout:g} seconds")


def _format_age(value) -> str:
    try:
        seconds = max(0, int(time.time() - float(value)))
    except (TypeError, ValueError):
        return "—"
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def _status_field(label: str, values: list[str], width: int) -> list[str]:
    """Format one human-facing status field with aligned wrapped continuations."""
    prefix = f"  {label + ':':<10}"
    continuation = " " * len(prefix)
    lines: list[str] = []
    for value in values:
        lines.extend(
            textwrap.wrap(
                value,
                width=max(width, len(prefix) + 20),
                initial_indent=prefix if not lines else continuation,
                subsequent_indent=continuation,
                break_long_words=False,
                break_on_hyphens=False,
            )
            or [prefix.rstrip()]
        )
    return lines


def _format_until(value) -> str:
    try:
        seconds = max(0, int(float(value) - time.time()))
    except (TypeError, ValueError):
        return "—"
    if seconds == 0:
        return "now"
    if seconds < 60:
        return f"in {seconds}s"
    if seconds < 3600:
        return f"in {(seconds + 59) // 60}m"
    return f"in {(seconds + 3599) // 3600}h"


def _runtime_summary(detail: str) -> str:
    """Turn structured key=value launch metadata into a short human sentence."""
    parts = [part.split("=", 1) for part in detail.split(", ")]
    if not parts or any(len(part) != 2 for part in parts):
        return detail
    fields = dict(parts)
    if "provider" not in fields:
        return detail
    values = [fields.pop("provider")]
    model = fields.pop("model", None)
    if model and model != values[0]:
        values.append(model)
    effort = fields.pop("effort", None)
    if effort and effort != "none":
        values.append(f"{effort} effort")
    # The desired sandbox is already shown alongside the configured agent.
    fields.pop("sandbox", None)
    values.extend(f"{key} {value}" for key, value in fields.items())
    return " · ".join(values)


def _legacy_backoff_reason(item: dict) -> str | None:
    """Recover the useful error tail written before old loops reduced it to ``rc=N``."""
    detail = str(item.get("detail") or "")
    if not re.fullmatch(r"(?:rc=\d+|no progress|timed out)", detail):
        return detail or None
    log_file = item.get("log_file")
    if not log_file:
        return None
    try:
        with Path(log_file).open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - 65536))
            lines = stream.read().decode(errors="replace").splitlines()
    except OSError:
        return None
    marker = next(
        (
            index
            for index in range(len(lines) - 1, -1, -1)
            if re.search(r"tauceti: round (?:rc=\d+|timed out|no progress)", lines[index])
        ),
        None,
    )
    if marker is None:
        return None
    summary = next(
        (
            lines[index].strip()
            for index in range(marker - 1, max(-1, marker - 25), -1)
            if lines[index].startswith("    ")
        ),
        None,
    )
    if not summary:
        return None
    provider = next(
        (
            match.group(1)
            for index in range(marker - 1, max(-1, marker - 25), -1)
            if (match := re.search(r"agent-([^:]+): exited", lines[index]))
        ),
        None,
    )
    prefix = f"{provider} agent: " if provider else ""
    return prefix + summary[-800:]


def _backoff_reason(item: dict) -> str:
    reason = item.get("failure_reason") or _legacy_backoff_reason(item)
    if reason:
        return str(reason)
    detail = str(item.get("detail") or "")
    match = re.fullmatch(r"rc=(\d+)", detail)
    return f"round exited with status {match.group(1)}" if match else (detail or "unknown failure")


def _worker_configuration_lines(item: dict, width: int) -> list[str]:
    """Render the desired worker definition independently of its transient runtime state."""
    raw = item.get("spec")
    spec = raw if isinstance(raw, dict) else {}
    selected = spec.get("only") if isinstance(spec.get("only"), list) else item.get("only")
    phases = [str(phase) for phase in selected] if selected else list(ALLOWED_TASKS)
    lines = _status_field("phases", [", ".join(phases)], width)

    agent = str(spec.get("agent") or item.get("agent") or "auto")
    sandbox = str(spec.get("sandbox") or item.get("sandbox") or "host")
    lines.extend(_status_field("agent", [f"{agent} · {sandbox} sandbox"], width))
    if spec.get("claude_billing") == "api":
        lines.extend(
            _status_field(
                "billing",
                ["Claude API · " + ("shared local grants" if spec.get("budget") else "no local budget")],
                width,
            )
        )
    github_account = spec.get("github_account") or item.get("github_account")
    if github_account:
        lines.extend(_status_field("github", [str(github_account)], width))

    pacing = "ignored (--ignore-quota; hard limits still apply)" if spec.get("ignore_quota") else "normal"
    if spec.get("claude_billing") != "api" and not spec.get("ignore_quota"):
        curves = item.get("pace_curves")
        running = (
            item.get("alive")
            and item.get("spec_hash")
            and item.get("actual_spec_hash") == item.get("spec_hash")
            and isinstance(curves, dict)
            and all(isinstance(curves.get(provider), str) for provider in PACE_PROVIDERS)
        )
        if not running:
            curves = effective_pace_specs(_pacing_environment(spec, inherited={}))
        label = "effective" if running else "configured"
        pacing += f" · {label} curves: " + ", ".join(f"{provider} {curves[provider]}" for provider in PACE_PROVIDERS)
    lines.extend(_status_field("pacing", [pacing], width))

    # Worth stating rather than leaving implicit: this worker rotates the operator's credentials.
    renews = []
    if spec.get("auto_refresh") and agent in ("auto", "claude"):
        renews.append("renews its own Claude access token (--auto-refresh)")
    env = spec.get("env") if isinstance(spec.get("env"), dict) else {}
    if env.get("TAUCETI_CODEX_AUTO_REFRESH") == "1" and agent in ("auto", "codex"):
        renews.append("renews its own Codex access token (TAUCETI_CODEX_AUTO_REFRESH)")
    if renews:
        lines.extend(_status_field("credential", renews, width))

    if "roadmap" in phases:
        focus = spec.get("roadmap_only")
        roadmap = "auto (random each round)" if focus is None else ("all areas" if focus == "" else str(focus))
        roadmap_values = [roadmap]
        skips = spec.get("roadmap_skip")
        if isinstance(skips, list) and skips:
            roadmap_values.append("skip: " + ", ".join(map(str, skips)))
        if spec.get("roadmap_targets"):
            roadmap_values.append("targets: " + str(spec["roadmap_targets"]))
            if spec.get("roadmap_targets_fallback"):
                roadmap_values.append("open work when the list offers none")
        if spec.get("goal"):
            roadmap_values.append("goal: " + str(spec["goal"]) + (" (only)" if spec.get("goal_only") else ""))
        identities = spec.get("roadmap_extra_identities")
        if isinstance(identities, list) and identities:
            roadmap_values.append("also treat as self: " + ", ".join(map(str, identities)))
        if spec.get("respect_claims", True) is False:
            roadmap_values.append("claims: ignored")
        lines.extend(_status_field("roadmap", roadmap_values, width))
    if spec.get("extra_roadmap_prompt"):
        guidance = " ".join(str(spec["extra_roadmap_prompt"]).split())
        if "roadmap" not in phases:
            guidance += " (unused: the roadmap phase is not enabled)"
        lines.extend(_status_field("guidance", [guidance], width))

    if spec.get("own_branches"):
        lines.extend(_status_field("branches", [f"only those matching {spec['own_branches']}"], width))
    reports = []
    if spec.get("progress_strategy"):
        reports.append(f"{spec['progress_strategy']} strategy")
        reports.append(f"at most {spec.get('progress_max_open', PROGRESS_MAX_OPEN)} open")
    skips = spec.get("progress_skip")
    if isinstance(skips, list) and skips:
        reports.append("skip: " + ", ".join(map(str, skips)))
    if reports:
        lines.extend(_status_field("reports", reports, width))

    if spec.get("source"):
        lines.extend(_status_field("source", [str(spec["source"])], width))

    authoring = []
    if spec.get("author_model"):
        authoring.append(f"model {spec['author_model']}")
    if spec.get("author_effort"):
        authoring.append(f"{spec['author_effort']} effort")
    if authoring:
        lines.extend(_status_field("author", [" · ".join(authoring)], width))

    options = []
    if spec.get("stream"):
        options.append("stream output")
    if spec.get("isolate_home"):
        options.append("isolated home")
    if spec.get("restart") and spec["restart"] != "always":
        options.append(f"restart: {spec['restart']}")
    if spec.get("reactions", True) is False:
        options.append("no reactions")
    if options:
        lines.extend(_status_field("options", options, width))
    # Show extra environment: a worker configured differently from its peers is otherwise
    # indistinguishable in the status output, and that is exactly when it matters (an A/B of a build
    # setting, a one-worker experiment). Names only — the values are in workers.toml, and printing
    # them onto a shared terminal or into a pasted bug report earns nothing.
    if isinstance(spec.get("env"), dict) and spec["env"]:
        lines.extend(_status_field("env", [", ".join(sorted(spec["env"]))], width))
    return lines


def _worker_status_lines(config: Path, snapshots: list[dict], online: bool, *, width: int) -> list[str]:
    lines = [f"manager: {'running' if online else 'offline'}", f"config:  {config}"]
    if not snapshots:
        return [*lines, "", "workers: none"]

    for item in snapshots:
        state = str(item["actual"])
        display_state = {
            "backoff": "backing off",
            "checking-quota": "checking quota",
            "waiting-github": "waiting for GitHub",
            "waiting-auth": "waiting for a forge to accept its credential",
            "waiting-quota": "waiting for quota",
            "waiting-build-cache": "waiting for a build cache",
        }.get(state, state)
        heading = f"{item['id']} — {display_state}"
        if item["desired"] == "stopped" or state in {"missing", "restarting", "stale", "stopped", "stopping"}:
            heading += f" (desired: {item['desired']})"
        lines.extend(["", heading])
        lines.extend(_worker_configuration_lines(item, width))
        phase = item.get("phase")
        if phase:
            work_values = [str(phase)]
            target = item.get("target")
            if target:
                # Round targets deliberately separate a human label and its URL with two spaces.
                work_values.extend(part for part in target.split("  ") if part)
            lines.extend(_status_field("work", work_values, width))
        age = _format_age(item.get("activity_at"))
        lines.extend(_status_field("activity", [f"{age} ago" if age != "—" else age], width))
        if item.get("alive") and item.get("drain_requested_at"):
            requested = _format_age(item["drain_requested_at"])
            lines.extend(_status_field("restart", [f"after the current round (requested {requested} ago)"], width))
        detail = item.get("detail")
        if state in ("backoff", "halted"):
            lines.extend(_status_field("reason", [_backoff_reason(item)], width))
        elif detail:
            # Quota summaries use three spaces between providers. Keeping each provider on its own
            # continuation line makes the bottleneck legible without coupling this view to quota types.
            detail_values = [part for part in detail.split("   ") if part]
            label = "quota" if state == "waiting-quota" else ("runtime" if state == "running" else "status")
            if state == "running":
                detail_values = [_runtime_summary(part) for part in detail_values]
            lines.extend(_status_field(label, detail_values, width))
        if state == "waiting-github" and item.get("wait_dependency"):
            cause = str(item.get("wait_reason") or "unavailable")
            if item.get("wait_detail"):
                cause += f" ({item['wait_detail']})"
            lines.extend(_status_field("waiting", [f"{item['wait_dependency']}: {cause}"], width))
        if item.get("next_action_at") and state in {
            "backoff",
            "waiting-github",
            "waiting-auth",
            "waiting-quota",
            "waiting-build-cache",
        }:
            label = "retry" if state == "backoff" else "recheck"
            lines.extend(_status_field(label, [_format_until(item["next_action_at"])], width))
        if budget := item.get("budget"):
            lines.extend(
                _status_field(
                    "budget",
                    [
                        f"${float(budget['balance']):.2f} balance · "
                        f"${float(budget['pending']):.2f} pending · ${float(budget['grant_rate']):.2f}/hour"
                    ],
                    width,
                )
            )
        if state == "backoff":
            lines.extend(_status_field("logs", [f"tauceti workers logs {item['id']}"], width))
        if state == "halted":
            workers = "tauceti workers"
            if config != default_workers_config().expanduser().resolve():
                workers += f" --config {shlex.quote(str(config))}"
            resume = f"{workers} clear-halt {item['id']}, then {workers} restart {item['id']}"
            lines.extend(_status_field("resume", [resume], width))
    return lines


def print_worker_status(config: Path, *, as_json: bool = False) -> bool:
    from .activity import cached, display

    specs = load_worker_specs(config)
    snapshots = worker_snapshots(specs)
    online = manager_request("ping")
    if as_json:
        print(
            json.dumps({"manager": online, "config": str(config), "workers": snapshots, "activity": cached()}, indent=2)
        )
    else:
        width = shutil.get_terminal_size(fallback=(100, 24)).columns
        print("\n".join(_worker_status_lines(config, snapshots, bool(online), width=width)))
        display(cached())
    healthy = bool(online) and all(item["desired"] == "stopped" or item.get("alive") for item in snapshots)
    return healthy


def _mutate_enabled(config: Path, wid: str, enabled: bool) -> None:
    with _config_lock(config):
        specs = load_worker_specs(config)
        if not any(spec.id == wid for spec in specs):
            raise WorkersError(f"unknown worker: {wid}")
        _write_worker_specs(
            config, [dataclasses.replace(spec, enabled=enabled) if spec.id == wid else spec for spec in specs]
        )
    if enabled:
        # Re-enabling is an explicit request to run, even for restart="never" or after a clean
        # on-failure exit. Clear the terminal policy record after persisting desired state.
        StatusPublisher(status_path(wid)).update(stopped_at=None, exit_code=None, state="queued")


def set_worker_enabled(config: Path, wid: str, enabled: bool) -> None:
    _mutate_enabled(config, wid, enabled)
    ensure_manager(config)
    if enabled:
        manager_request("enable", id=wid)


def _non_negative_seconds(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected seconds, got {raw!r}") from None
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError(f"expected a non-negative number of seconds, got {raw!r}")
    return value


def restart_worker(config: Path, wid: str, *, timeout: float | None = None, wait: bool = False) -> None:
    """Restart one worker on the current runtime once its round in flight has finished.

    Between rounds it restarts at once. `timeout` bounds the wait, after which the worker is
    stopped as before, discarding the unfinished round. With `wait`, return only once a new
    instance is running; otherwise return as soon as the manager has accepted the request."""
    specs = load_worker_specs(config)
    spec = next((spec for spec in specs if spec.id == wid), None)
    if spec is None:
        raise WorkersError(f"unknown worker: {wid}")
    ensure_manager(config)
    ping = manager_request("ping") or {}
    if not ping.get("graceful_restart") and timeout != 0:
        raise WorkersError(
            "the running worker manager predates graceful restarts and would kill the round in flight; "
            "restart the manager first (`tauceti workers manager-stop --leave-workers`), "
            "or pass --timeout 0 to stop the worker at once"
        )
    before = runner_status(wid)
    instance = before.get("instance")
    request = {"id": wid} if timeout is None else {"id": wid, "timeout": timeout}
    response = manager_request("restart", **request)
    if not response or not response.get("ok"):
        error = (response or {}).get("error")
        raise WorkersError(f"worker manager did not accept the restart request{': ' + error if error else ''}")
    if not wait or not spec.enabled:
        return
    if before.get("alive"):
        limit = "" if timeout is None else f" (at most {timeout:g}s)"
        print(f"{wid}: waiting for its current round to finish{limit}", file=sys.stderr, flush=True)
    checked = time.monotonic()
    while True:
        current = runner_status(wid)
        if current.get("instance") and current.get("instance") != instance:
            if current.get("alive"):
                print(f"{wid}: restarted", file=sys.stderr, flush=True)
                return
            if current.get("stopped_at"):
                raise WorkersError(
                    f"{wid} restarted, but the new instance exited ({current.get('state')}); "
                    f"see `tauceti workers logs {wid}`"
                )
        if time.monotonic() - checked >= 30:
            if not manager_request("ping"):
                raise WorkersError(f"worker manager went offline before {wid} restarted")
            checked = time.monotonic()
        time.sleep(0.5)


def _remove_spec(config: Path, wid: str) -> None:
    with _config_lock(config):
        specs = load_worker_specs(config)
        if not any(spec.id == wid for spec in specs):
            raise WorkersError(f"unknown worker: {wid}")
        _write_worker_specs(config, [spec for spec in specs if spec.id != wid])


def add_dashboard_worker(
    config: Path,
    *,
    only: str | None,
    agent: str,
    bubble: bool,
    roadmap_only: str | None,
    roadmap_skip: str | None,
    github_account: str | None = None,
    extra_roadmap_prompt: str | None = None,
    own_branches: str | None = None,
    roadmap_targets: str | None = None,
    roadmap_targets_fallback: bool = False,
    goal: str | None = None,
    goal_only: bool = False,
) -> WorkerSpec:
    with _config_lock(config):
        try:
            specs = load_worker_specs(config)
        except WorkersError:
            if config.exists():
                raise
            specs = []
        spec = WorkerSpec(
            id=next_worker_id(specs),
            github_account=github_account,
            agent=agent,
            only=(only,) if only else (),
            sandbox="bubble" if bubble else "host",
            roadmap_only=roadmap_only,
            roadmap_skip=tuple(part.strip() for part in (roadmap_skip or "").split(",") if part.strip()),
            extra_roadmap_prompt=extra_roadmap_prompt,
            own_branches=_own_branches(own_branches, "own_branches"),
            roadmap_targets=_roadmap_targets(
                str(Path(roadmap_targets).expanduser().resolve()) if roadmap_targets else None, "roadmap_targets"
            ),
            roadmap_targets_fallback=roadmap_targets_fallback,
            goal=_goal(goal, "goal"),
            goal_only=goal_only and bool(goal),
        )
        if spec.goal and spec.roadmap_targets is not None:
            raise WorkersError("goal and roadmap_targets are exclusive: a goal is a target list")
        _write_worker_specs(config, [*specs, spec])
    ensure_manager(config)
    return spec


def _follow_log(worker_id: str, initial_path: Path, lines: int, follow: bool) -> int:
    """Tail a worker across wrapper restarts, switching when status names a new durable log."""
    current = initial_path
    src = None
    try:
        while True:
            raw = read_json(status_path(worker_id)).get("log_file")
            candidate = Path(raw) if isinstance(raw, str) and raw else current
            if candidate != current or src is None:
                if not candidate.exists():
                    if not follow:
                        workers_die(f"log does not exist: {candidate}")
                    time.sleep(0.25)
                    continue
                if src is not None:
                    src.close()
                    print(f"\n--- {worker_id} restarted; following {candidate} ---", flush=True)
                current = candidate
                src = current.open(errors="replace")
                content = src.readlines()
                sys.stdout.writelines(content[-lines:])
                sys.stdout.flush()
                if not follow:
                    return 0
            chunk = src.read()
            if chunk:
                sys.stdout.write(chunk)
                sys.stdout.flush()
            else:
                time.sleep(0.25)
    finally:
        if src is not None:
            src.close()


def _tmux_shell(argv: list[str]) -> str:
    env = self_env()
    assignments = [
        f"PYTHONPATH={env['PYTHONPATH']}",
        f"TAUCETI_WORKERS_STATE_DIR={workers_state_dir()}",
        f"TAUCETI_RUNTIME_DIR={workers_runtime_dir()}",
    ]
    return shlex.join([shutil.which("env") or "/usr/bin/env", *assignments, *argv])


def cmd_tmux(config: Path, attach: bool) -> int:
    tmux = shutil.which("tmux")
    if tmux is None:
        workers_die("tmux is not installed; it is optional and workers continue without it")
    specs = load_worker_specs(config)
    exists = subprocess.run([tmux, "has-session", "-t", TMUX_SESSION], capture_output=True).returncode == 0
    if not exists:
        subprocess.run(
            [
                tmux,
                "new-session",
                "-d",
                "-s",
                TMUX_SESSION,
                "-n",
                "dashboard",
                _tmux_shell(self_argv("workers", "--config", config, "status", "--watch")),
            ],
            check=True,
        )
        subprocess.run(
            [tmux, "set-window-option", "-t", f"{TMUX_SESSION}:dashboard", "@tauceti-managed", "dashboard"],
            check=True,
        )
    result = subprocess.run(
        [tmux, "list-windows", "-t", TMUX_SESSION, "-F", "#{window_name}\t#{@tauceti-managed}"],
        capture_output=True,
        text=True,
        check=True,
    )
    managed = {}
    for line in result.stdout.splitlines():
        name, _, marker = line.partition("\t")
        managed[name] = marker
    windows = set(managed)
    wanted = {spec.id for spec in specs if spec.enabled}
    for spec in specs:
        name = spec.id
        if spec.enabled and name not in windows:
            subprocess.run(
                [
                    tmux,
                    "new-window",
                    "-d",
                    "-t",
                    TMUX_SESSION,
                    "-n",
                    name,
                    _tmux_shell(self_argv("workers", "--config", config, "logs", spec.id, "--follow")),
                ],
                check=True,
            )
            subprocess.run(
                [tmux, "set-window-option", "-t", f"{TMUX_SESSION}:{name}", "@tauceti-managed", "worker"],
                check=True,
            )
    for name in sorted(name for name, marker in managed.items() if marker == "worker" and name not in wanted):
        subprocess.run([tmux, "kill-window", "-t", f"{TMUX_SESSION}:{name}"], check=False)
    if attach:
        action = "switch-client" if os.environ.get("TMUX") else "attach-session"
        os.execvp(tmux, [tmux, action, "-t", TMUX_SESSION])
    print(f"tmux session {TMUX_SESSION!r} is ready")
    return 0


def _service_command(config: Path) -> list[str]:
    fleet = fleet_dir()
    # Fleet repoints <fleet>/bin/tauceti at each worker revision it pins, and may delete older
    # revisions. The unit must name that launcher, not whichever `tauceti` is first on PATH or the
    # revision that happened to run the install, so a restart picks up the pinned revision.
    if fleet is not None:
        launcher = fleet / "bin" / "tauceti"
        if not launcher.is_file():
            raise WorkersError(f"Fleet's worker launcher {launcher} is missing; run `tauceti-fleet update local` first")
        return [str(launcher), "workers", "--config", str(config), "manager"]
    entry = entry_cmd()
    if len(entry) == 1 and not Path(entry[0]).is_absolute():
        entry[0] = shutil.which(entry[0]) or entry[0]
    return [*entry, "workers", "--config", str(config), "manager"]


def _service_working_directory() -> Path:
    # An installed package (a Fleet runtime, a uv tool) lives in a directory that an update replaces
    # or deletes, and systemd refuses to start a unit whose working directory is missing. A source
    # checkout keeps its repository root.
    from .paths import HERE, INSTALLED, login_home

    return login_home() if INSTALLED else HERE


def _systemd_quote(value: str) -> str:
    return json.dumps(value.replace("%", "%%"))


def _service_environment() -> dict[str, str]:
    from .paths import INSTALLED, legacy_data_root

    # cli_main puts its own runtime's scripts/ first on PATH at every start. Freezing that entry into
    # the unit would leave a path to one runtime revision behind after an update.
    path = os.pathsep.join(
        entry
        for entry in os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin").split(os.pathsep)
        if Path(entry).parts[-2:] != ("tauceti_worker", "scripts") and entry != str(HERE / "scripts")
    )
    service_env = {
        "PATH": path,
        # A source checkout needs its root on the path. An installed package is importable already,
        # and its directory belongs to one runtime revision, which an update may delete.
        "PYTHONPATH": "" if INSTALLED else self_env()["PYTHONPATH"],
    }
    runtime_bundle = ensure_ssl_cert_file({})
    configured = os.environ.get("SSL_CERT_FILE")
    advertised = os.environ.get("NIX_SSL_CERT_FILE")
    advertised_path = None
    if advertised:
        try:
            candidate = Path(advertised).expanduser()
            if candidate.is_file():
                advertised_path = str(candidate)
        except (OSError, RuntimeError):
            pass
    if configured and configured not in (runtime_bundle, advertised_path):
        # Explicit operator configuration wins, including an unusual or currently absent path.
        service_env["SSL_CERT_FILE"] = configured
    elif advertised_path:
        # The unit may outlive a Nix store path. Preserve it as a candidate, not as the final
        # SSL_CERT_FILE, so cli_main revalidates it and can fall back or warn after collection.
        service_env["NIX_SSL_CERT_FILE"] = advertised_path
    if INSTALLED or os.environ.get("TAUCETI_LEGACY_DATA_ROOT"):
        # The unit must keep this installation's data root, including an XDG_DATA_HOME choice.
        service_env["TAUCETI_LEGACY_DATA_ROOT"] = str(legacy_data_root().resolve())
    return service_env


WORKER_SLICE = "tauceti-workers.slice"
# Resource limits on the worker slice cover the manager and every worker scope, as the service's own
# cgroup did before workers moved into scopes. Values use systemd's syntax.
SLICE_LIMITS = {"cpu_quota": "CPUQuota", "memory_high": "MemoryHigh", "memory_max": "MemoryMax"}
# A size in bytes or with a base-1024 suffix, a percentage of physical memory, or no limit.
_MEMORY = r"(?:[0-9]+(?:\.[0-9]+)?[KMGTPE]?|100(?:\.0+)?%|[0-9]{1,2}(?:\.[0-9]+)?%|infinity)"
_SLICE_LIMIT_SYNTAX = {
    "CPUQuota": re.compile(r"[0-9]+(?:\.[0-9]+)?%"),
    "MemoryHigh": re.compile(_MEMORY),
    "MemoryMax": re.compile(_MEMORY),
}


def _slice_path() -> Path:
    return _service_path().with_name(WORKER_SLICE)


def _installed_slice_limits() -> dict[str, str]:
    """The limits a previous install wrote, so a reinstall without options keeps them."""
    try:
        lines = _slice_path().read_text().splitlines()
    except FileNotFoundError:
        return {}
    limits = {}
    for line in lines:
        key, _, value = line.partition("=")
        if key in _SLICE_LIMIT_SYNTAX and value.strip():
            # Kept as written, including a value this check would not accept, rather than dropped.
            limits[key] = value.strip()
    return limits


def slice_limits(requested: dict[str, str | None]) -> dict[str, str]:
    """Merge requested limits over the installed ones; an empty value removes a limit."""
    limits = _installed_slice_limits()
    for option, key in SLICE_LIMITS.items():
        value = requested.get(option)
        if value is None:
            continue
        if value == "":
            limits.pop(key, None)
        elif _SLICE_LIMIT_SYNTAX[key].fullmatch(value) and (
            value == "infinity" or float(value.rstrip("%KMGTPE")) > 0  # systemd ignores a zero limit
        ):
            limits[key] = value
        else:
            raise WorkersError(f"--{option.replace('_', '-')} {value!r} is not a systemd {key}= value")
    return limits


def _systemd_slice(limits: dict[str, str]) -> str:
    settings = "".join(f"{key}={limits[key]}\n" for key in SLICE_LIMITS.values() if key in limits)
    return f"""[Unit]
Description=Tau Ceti workers and their manager

[Slice]
{settings}"""


def _systemd_unit(config: Path) -> str:
    command = " ".join(_systemd_quote(part) for part in _service_command(config))
    # Assignment values are not shell syntax: quotes become literal in WorkingDirectory=. Escape the
    # small set systemd treats specially while keeping the path absolute after parsing.
    working_directory = str(_service_working_directory()).replace("\\", "\\\\").replace(" ", "\\x20").replace("%", "%%")
    # Each worker moves itself into a transient scope under this slice, so restarting the manager
    # (an update, a crash) adopts running workers instead of stopping them mid-round, as Fleet does.
    service_environment = {**_service_environment(), worker_scopes.SLICE_ENV: WORKER_SLICE}
    environment = "\n".join(
        f"Environment={_systemd_quote(name + '=' + value)}" for name, value in service_environment.items()
    )
    return f"""[Unit]
Description=Keep configured Tau Ceti workers running

[Service]
Type=simple
Slice={WORKER_SLICE}
WorkingDirectory={working_directory}
ExecStart={command}
{environment}
Restart=always
RestartSec=5s
TimeoutStopSec=30s

[Install]
WantedBy=default.target
"""


def _launchd_label() -> str:
    return "org.tauceti.workers"


def _service_path() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "LaunchAgents" / f"{_launchd_label()}.plist"
    raw = os.environ.get("XDG_CONFIG_HOME")
    base = Path(raw).expanduser() if raw else Path.home() / ".config"
    return base / "systemd" / "user" / "tauceti-workers.service"


def service_action(action: str, config: Path, limits: dict[str, str | None] | None = None) -> int:
    path = _service_path()
    requested = {key: value for key, value in (limits or {}).items() if value is not None}
    if requested and (action != "install" or sys.platform == "darwin"):
        raise WorkersError("worker slice limits apply only to `service install` on Linux")
    if sys.platform == "darwin":
        domain = f"gui/{os.getuid()}"
        service = f"{domain}/{_launchd_label()}"
        if action in ("install", "start", "restart"):
            probe = subprocess.run(["launchctl", "print", domain], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if probe.returncode:
                raise WorkersError("macOS LaunchAgents require an active graphical login session")
        if action == "install":
            path.parent.mkdir(parents=True, exist_ok=True)
            workers_state_dir().mkdir(parents=True, exist_ok=True)
            payload = {
                "Label": _launchd_label(),
                "ProgramArguments": _service_command(config),
                "WorkingDirectory": str(_service_working_directory()),
                "RunAtLoad": True,
                "KeepAlive": True,
                "EnvironmentVariables": _service_environment(),
                "StandardOutPath": str(workers_state_dir() / "manager.log"),
                "StandardErrorPath": str(workers_state_dir() / "manager.log"),
            }
            if path.is_symlink():
                path.unlink()
            path.write_bytes(plistlib.dumps(payload))
            subprocess.run(["launchctl", "bootout", service], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["launchctl", "bootstrap", domain, str(path)], check=True)
            print(f"installed and started {path}")
            return 0
        if action == "uninstall":
            subprocess.run(["launchctl", "bootout", service], check=False)
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            return 0
        if action == "status":
            return subprocess.run(["launchctl", "print", service]).returncode
        if action in ("stop", "restart"):
            result = subprocess.run(["launchctl", "bootout", service])
            if action == "stop":
                return result.returncode
        # Bootstrap (rather than kickstart) also restores a service previously booted out by `stop`.
        return subprocess.run(["launchctl", "bootstrap", domain, str(path)]).returncode
    systemctl = shutil.which("systemctl")
    if systemctl is None:
        workers_die("systemctl is unavailable; run `tauceti workers manager` directly")
    if action == "install":
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink():
            path.unlink()
        slice_text = _systemd_slice(slice_limits(requested))
        if _slice_path().is_symlink():
            _slice_path().unlink()
        _slice_path().write_text(slice_text)
        path.write_text(_systemd_unit(config))
        # A reload applies changed slice limits to the running slice; workers keep running.
        subprocess.run([systemctl, "--user", "daemon-reload"], check=True)
        subprocess.run([systemctl, "--user", "enable", "--now", path.name], check=True)
        from .config import Die
        from .retention import install_timer

        try:
            install_timer()
        except (Die, OSError, subprocess.SubprocessError) as error:
            print(f"warning: worker service started; cleanup timer unavailable: {error}", file=sys.stderr)
        print(f"installed and started {path}")
        return 0
    if action == "uninstall":
        subprocess.run([systemctl, "--user", "disable", "--now", path.name], check=False)
        for unit in (path, _slice_path()):
            try:
                unit.unlink()
            except FileNotFoundError:
                pass
        subprocess.run([systemctl, "--user", "daemon-reload"], check=True)
        return 0
    return subprocess.run([systemctl, "--user", action, path.name]).returncode


def parse_legacy_config(path: Path) -> list[WorkerSpec]:
    try:
        lines = path.read_text().splitlines()
    except OSError as exc:
        raise WorkersError(f"cannot read {path}: {exc}") from None
    specs: list[WorkerSpec] = []
    for number, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            argv = shlex.split(line)
        except ValueError as exc:
            raise WorkersError(f"{path}:{number}: {exc} (a value spanning several lines cannot be imported)") from None
        if len(argv) < 3 or Path(argv[0]).name != "tauceti" or argv[1] != "work" or "--loop" not in argv:
            raise WorkersError(f"{path}:{number}: expected a `tauceti work --loop` command")
        values: dict = {"only": []}
        flags = iter(argv[2:])
        for token in flags:
            if token in ("--loop", "--host"):
                continue
            if token in (
                "--ignore-quota",
                "--auto-refresh",
                "--stream",
                "--isolate-home",
                "--bubble",
                "--self-tested",
                "--full-quality",
                "--all-roadmaps",
            ):
                values[
                    {
                        "--ignore-quota": "ignore_quota",
                        "--auto-refresh": "auto_refresh",
                        "--stream": "stream",
                        "--isolate-home": "isolate_home",
                        "--bubble": "bubble",
                        "--self-tested": "self_tested",
                        "--full-quality": "full_quality",
                        "--all-roadmaps": "all_roadmaps",
                    }[token]
                ] = True
                continue
            if token == "--ignore-claims":
                values["respect_claims"] = False
                continue
            if token == "--no-all-roadmaps":
                values["all_roadmaps"] = False
                continue
            if token in ("--not-full-quality", "--no-full-quality"):
                values["full_quality"] = False
                continue
            if token.startswith("--") and "=" in token:
                token, value = token.split("=", 1)
            else:
                try:
                    value = next(flags)
                except StopIteration:
                    raise WorkersError(f"{path}:{number}: {token} needs a value") from None
            key = {
                "--worker-id": "id",
                "--agent": "agent",
                "--github-account": "github_account",
                "--github-state-url": "github_state_url",
                "--github-state-token-file": "github_state_token_file",
                "--max-open-prs": "max_open_prs",
                "--only": "only",
                "--roadmap-only": "roadmap_only",
                "--roadmap-skip": "roadmap_skip",
                "--roadmap-extra-identities": "roadmap_extra_identities",
                "--extra-roadmap-prompt": "extra_roadmap_prompt",
                "--source": "source",
                "--author-model": "author_model",
                "--author-effort": "author_effort",
                "--pace": "pace",
            }.get(token)
            if key is None:
                raise WorkersError(f"{path}:{number}: unsupported legacy argument {token}")
            values[key] = (
                value.split(",")
                if key in ("only", "roadmap_skip", "roadmap_extra_identities")
                else (positive_integer(value) if key == "max_open_prs" else value)
            )
        if not values.get("id"):
            raise WorkersError(f"{path}:{number}: persistent workers need an explicit --worker-id")
        if values.pop("bubble", False):
            values["sandbox"] = "bubble"
        specs.append(WorkerSpec.from_dict(values, number))
    return specs


def add_workers_parser(subparsers) -> None:
    workers = subparsers.add_parser(
        "workers",
        help="configure, supervise, and monitor persistent workers",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Configure and inspect persistent workers declared in workers.toml. A manager\n"
        "reconciles the file, starting, stopping, and restarting workers to match it. The\n"
        "workers outlive the terminal that created them. With no action, show desired and\n"
        "actual state.",
        epilog=WORKERS_EPILOG,
    )
    workers.add_argument(
        "--config", type=Path, default=default_workers_config(), help="workers.toml path (default: discovered config)"
    )
    workers.set_defaults(json=False, watch=False)
    actions = workers.add_subparsers(dest="workers_action")
    status = actions.add_parser("status", help="show desired and actual worker state")
    status.add_argument("--json", action="store_true", help="emit the state as JSON")
    status.add_argument("--watch", action="store_true", help="refresh every two seconds until interrupted")
    apply = actions.add_parser("apply", help="validate and reconcile the configuration")
    apply.add_argument("--check", action="store_true", help="validate only; do not contact or start the manager")
    descriptions = {
        "enable": "persist desired running state",
        "disable": "persist desired stopped state",
        "restart": "restart one worker after its current round, without changing desired state",
        "remove": "remove a worker definition and stop it",
        "clear-halt": "show and remove a worker's identity halt record, as that worker",
    }
    for action in ("enable", "disable", "restart", "remove", "clear-halt"):
        item = actions.add_parser(action, help=descriptions[action])
        item.add_argument("worker_id", help="worker id")
        if action == "restart":
            item.description = (
                "Restart a worker on the current runtime after it finishes its current round. A worker "
                "between rounds restarts at once. Waits until the new instance is running."
            )
            item.add_argument(
                "--timeout",
                type=_non_negative_seconds,
                metavar="SECONDS",
                help="stop the worker after this long even if its round is unfinished, discarding that "
                "round (default: wait for the round, which TAUCETI_ROUND_TIMEOUT still bounds)",
            )
            item.add_argument(
                "--no-wait",
                action="store_true",
                help="return once the manager accepts the request instead of waiting for the restart",
            )
    add = actions.add_parser("add", help="add an enabled persistent worker definition")
    add.add_argument("--claude-billing", choices=["subscription", "api"], default="subscription")
    add.add_argument("--budget", action="store_true")
    add.add_argument("--anthropic-api-key-file")
    add.add_argument("worker_id", nargs="?", help="stable id (default: next free workerN)")
    add.add_argument("--agent", choices=AGENTS, default="auto", help="agent for each round (default: auto)")
    add.add_argument("--max-open-prs", type=positive_integer, default=MAX_OPEN_PRS)
    add.add_argument("--github-state-url")
    add.add_argument("--github-state-token-file")
    add.add_argument(
        "--github-account",
        default=argparse.SUPPRESS,
        help="GitHub login for this worker (independent of its agent account)",
    )
    add.add_argument("--only", default="", help="comma-separated work phases (default: full cascade)")
    add.add_argument(
        "--sandbox", choices=("host", "bubble"), default="host", help="where eligible phases run (default: host)"
    )
    add.add_argument(
        "--ignore-quota",
        action="store_true",
        help="ignore soft pacing for explicit codex/claude; Kiro/Grok/OpenRouter are already unpaced",
    )
    add.add_argument(
        "--auto-refresh",
        action="store_true",
        help="renew this worker's Claude access token when it expires, instead of parking until a "
        "human runs `claude`. Only safe when nothing else uses the same credential file "
        "(see `tauceti work --help`)",
    )
    add.add_argument("--self-tested", action="store_true", help="apply the self-tested label after local verification")
    add.add_argument(
        "--not-full-quality",
        dest="full_quality",
        action="store_false",
        default=None,
        help="run only quality-pass checks Q1, Q2 and Q5, not all five (writes full_quality = false)",
    )
    add.add_argument(
        "--full-quality",
        dest="full_quality",
        action="store_true",
        default=None,
        help="run all five quality-pass checks even under $TAUCETI_FULL_QUALITY=0 (writes full_quality = true); "
        "with neither flag the worker inherits the environment, which means all five when unset",
    )
    add.add_argument("--roadmap-only", help="pin roadmap rounds to an area, comma-separated area list, or umbrella")
    add.add_argument("--roadmap-skip", default="", help="comma-separated roadmap areas to exclude")
    add.add_argument(
        "--all-roadmaps",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="draw roadmap areas from every roadmap, not only the core ones (--no-all-roadmaps: only the core "
        "ones, whatever $TAUCETI_ALL_ROADMAPS the runner inherits; neither: as it inherits)",
    )
    add.add_argument("--roadmap-targets", metavar="FILE", help="operator target list that roadmap rounds author from")
    add.add_argument(
        "--roadmap-targets-fallback",
        action="store_true",
        help="author open work in a roadmap round the target list offers nothing",
    )
    add.add_argument("--goal", metavar="NAME", help="goal of the roadmap repository that roadmap rounds author from")
    add.add_argument(
        "--goal-only", action="store_true", help="with --goal, author nothing when no goal item is eligible"
    )
    add.add_argument("--extra-roadmap-prompt", help="extra guidance for roadmap rounds, appended to the agent's prompt")
    add.add_argument("--source", help="source repository; requires roadmap in --only and one pinned roadmap area")
    add.add_argument("--author-model", help="exact authoring model; needs an explicit --agent")
    add.add_argument("--author-effort", help="reasoning effort for an explicit codex/claude/agy/kiro/grok agent")
    add.add_argument("--pace", help="soft pacing curve as time%%:budget%% points, e.g. 0:10,50:70,90:90")
    for provider in PACE_PROVIDERS:
        add.add_argument(f"--pace-{provider}", help=f"soft pacing curve for {provider}'s windows only")
    add.add_argument("--stream", action="store_true", help="keep the agent transcript in the console log")
    add.add_argument(
        "--isolate-home",
        action="store_true",
        help="force credential isolation for id 'default'; other ids are isolated automatically",
    )
    logs = actions.add_parser("logs", help="show a worker's durable console log")
    logs.add_argument("worker_id", help="worker id")
    logs.add_argument("--follow", "-f", action="store_true", help="keep printing, across worker restarts")
    logs.add_argument("--lines", type=int, default=100, help="initial trailing line count (default: 100)")
    tmux = actions.add_parser("tmux", help="open an optional tmux workspace that tails worker logs")
    tmux.add_argument("--no-attach", action="store_true", help="build the session but stay in this shell")
    manager = actions.add_parser("manager", help="run the portable desired-state reconciler")
    manager.add_argument(
        "--interval", type=float, default=DEFAULT_INTERVAL, help="seconds between reconciliations (default: 2)"
    )
    stop = actions.add_parser("manager-stop", help="stop the detached manager and, by default, its workers")
    stop.add_argument(
        "--leave-workers", action="store_true", help="leave workers running for another manager to take over"
    )
    service = actions.add_parser("service", help="manage the systemd user service or macOS LaunchAgent")
    service.add_argument(
        "service_action",
        choices=("install", "uninstall", "start", "stop", "restart", "status"),
        help="service operation",
    )
    for option, key in SLICE_LIMITS.items():
        service.add_argument(
            f"--{option.replace('_', '-')}",
            metavar=key.upper(),
            help=f"set {key}= on {WORKER_SLICE} at install (Linux); an empty value removes it, "
            "and an omitted option keeps the installed value",
        )
    edit = actions.add_parser("edit", help="open workers.toml in $VISUAL or $EDITOR")
    edit.add_argument("--editor", help="editor command to use instead of $VISUAL or $EDITOR")
    imp = actions.add_parser("import", help="import legacy workers.conf commands")
    imp.add_argument("legacy", type=Path, help="legacy workers.conf path")
    imp.add_argument("--force", action="store_true", help="overwrite an existing workers.toml")


def cmd_workers(args) -> int:
    action = args.workers_action or "status"
    config = args.config.expanduser().resolve()
    try:
        adopt_manager_dirs(config)
        if action == "status":
            while True:
                try:
                    healthy = print_worker_status(config, as_json=args.json)
                except WorkersError as exc:
                    if not args.watch:
                        raise
                    healthy = False
                    print(f"tauceti workers: {exc}", file=sys.stderr)
                if not args.watch:
                    return 0 if healthy else 1
                time.sleep(2)
                if sys.stdout.isatty():
                    print("\033[H\033[2J", end="")
        if action == "apply":
            specs = load_worker_specs(config)
            print(f"valid: {len(specs)} worker(s) in {config}")
            if not args.check:
                ensure_manager(config)
            return 0
        if action in ("enable", "disable"):
            set_worker_enabled(config, args.worker_id, action == "enable")
            return 0
        if action == "add":
            with _config_lock(config):
                try:
                    specs = load_worker_specs(config)
                except WorkersError:
                    if config.exists():
                        raise
                    specs = []
                wid = args.worker_id or next_worker_id(specs)
                if any(spec.id == wid for spec in specs):
                    raise WorkersError(f"worker already exists: {wid}")
                raw = {
                    "id": wid,
                    "max_open_prs": args.max_open_prs,
                    "agent": args.agent,
                    "only": [item for item in args.only.split(",") if item],
                    "sandbox": args.sandbox,
                    "ignore_quota": args.ignore_quota,
                    "auto_refresh": args.auto_refresh,
                    "self_tested": args.self_tested,
                    "full_quality": args.full_quality,
                    "roadmap_skip": [item for item in args.roadmap_skip.split(",") if item],
                    "all_roadmaps": args.all_roadmaps,
                    "roadmap_targets": str(Path(args.roadmap_targets).expanduser().resolve())
                    if args.roadmap_targets
                    else None,
                    "roadmap_targets_fallback": args.roadmap_targets_fallback,
                    "goal": args.goal,
                    "goal_only": args.goal_only,
                    "stream": args.stream,
                    "isolate_home": args.isolate_home,
                    "claude_billing": args.claude_billing,
                    "budget": args.budget,
                    "anthropic_api_key_file": str(Path(args.anthropic_api_key_file).expanduser().resolve())
                    if args.anthropic_api_key_file
                    else None,
                }
                for key in (
                    "github_account",
                    "github_state_url",
                    "github_state_token_file",
                    "roadmap_only",
                    "extra_roadmap_prompt",
                    "source",
                    "author_model",
                    "author_effort",
                    "pace",
                    "pace_claude",
                    "pace_codex",
                    "pace_agy",
                ):
                    value = getattr(args, key, None)
                    if value is not None:
                        raw[key] = value
                spec = WorkerSpec.from_dict(raw, len(specs))
                _write_worker_specs(config, [*specs, spec])
            ensure_manager(config)
            print(f"added {spec.id}")
            return 0
        if action == "remove":
            _remove_spec(config, args.worker_id)
            ensure_manager(config)
            return 0
        if action == "restart":
            try:
                restart_worker(config, args.worker_id, timeout=args.timeout, wait=not args.no_wait)
            except KeyboardInterrupt:
                print(
                    f"\n{args.worker_id}: still restarting; the manager restarts it once its round finishes",
                    file=sys.stderr,
                )
                return 130
            return 0
        if action == "clear-halt":
            return clear_worker_halt(config, args.worker_id)
        if action == "logs":
            item = next((item for item in worker_snapshots(config=config) if item["id"] == args.worker_id), None)
            if item is None:
                raise WorkersError(f"unknown worker: {args.worker_id}")
            raw = item.get("log_file")
            if not raw:
                raise WorkersError(f"worker {args.worker_id} has no log yet")
            return _follow_log(args.worker_id, Path(raw), args.lines, args.follow)
        if action == "tmux":
            return cmd_tmux(config, not args.no_attach)
        if action == "manager":
            return run_manager(config, args.interval)
        if action == "manager-stop":
            response = manager_request("shutdown", stop_workers=not args.leave_workers)
            if not response:
                workers_die("manager is offline")
            wait_manager_stopped()
            return 0
        if action == "service":
            try:
                return service_action(
                    args.service_action, config, {option: getattr(args, option) for option in SLICE_LIMITS}
                )
            except (OSError, subprocess.CalledProcessError) as exc:
                raise WorkersError(f"service {args.service_action} failed: {exc}") from None
        if action == "edit":
            if not config.exists():
                save_worker_specs(config, [])
            editor = args.editor or os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
            argv = shlex.split(editor) + [str(config)]
            return subprocess.run(argv).returncode
        if action == "import":
            if config.exists() and not args.force:
                raise WorkersError(f"refusing to overwrite {config}; pass --force")
            specs = parse_legacy_config(args.legacy)
            save_worker_specs(config, specs)
            print(f"imported {len(specs)} worker(s) into {config}")
            return 0
    except WorkersError as exc:
        workers_die(str(exc))
    return 64
