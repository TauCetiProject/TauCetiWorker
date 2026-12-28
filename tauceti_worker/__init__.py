"""tauceti_worker — the Tau Ceti worker.

Bare `tauceti` opens a dashboard + launcher; `tauceti work [--loop]` does the work (one round, or
the driver loop); `tauceti status` prints the read-only survey.

The worker acts on TauCetiProject/TauCeti as the authenticated `gh` account, and treats that
account's own PRs as the ones it tends. Each round does exactly ONE unit of work, chosen in
priority order: rebase -> bump -> lint-repair -> progress -> fix-ci -> fix -> review -> roadmap.
Work of any of those kinds on an automatic Mathlib bump PR comes before all other work.

This package was split from a single-file script for navigability. The split is behaviour-
preserving. For both the test harness (which reaches `tauceti_worker.<NAME>`) and the historical
single-module API, every submodule's top-level name is flattened into the package namespace below;
the submodules themselves stay importable (e.g. `tauceti_worker.github`) so a test can monkeypatch
a function on the module that actually looks it up.
"""
# ruff: noqa: E402

from __future__ import annotations

_RUST_MIN_STACK = 256 * 1024 * 1024


def _raise_stack_limit() -> None:
    # leantar 0.1.21 (Lean v4.37.0-rc1) overflows the default 8 MiB stack on a large olean (exit 139).
    # Every process of this package raises its soft stack limit to the hard limit on import, so the
    # Lake builds, cache staging and restores it starts inherit it, whatever its entry point.
    # RLIMIT_STACK sizes only the main thread: leantar unpacks a multi-archive batch on Rust threads,
    # whose stacks default to 2 MiB whatever the rlimit, and abort with "has overflowed its stack".
    # RUST_MIN_STACK sizes those; it reserves address space, and only touched pages use memory.
    import os

    os.environ.setdefault("RUST_MIN_STACK", str(_RUST_MIN_STACK))
    try:
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_STACK)
        if soft != hard:
            resource.setrlimit(resource.RLIMIT_STACK, (hard, hard))
    except (ImportError, OSError, ValueError):
        pass


_raise_stack_limit()


def _bound_http_connects() -> None:
    # Every HTTP request this package makes (Forgejo, GitHub, usage and OAuth endpoints) connects
    # with short per-address timeouts and falls through to the next address, so a host with a dead
    # IPv6 route to the forge does not spend a whole read timeout per request (net_connect).
    from .net_connect import install

    install()


_bound_http_connects()


from tauceti_tools.project import bootstrap_qualified as _bootstrap_project


def _bootstrap_worker_project():
    project = _bootstrap_project()
    if project is None:
        return
    import os

    from tauceti_tools.forge import GITHUB
    from tauceti_tools.project import QUALIFIED_CONTEXT_VARIABLES

    from .source_project import shared_settings

    reference = project.repository_ref("content")
    settings = shared_settings(project)
    if reference.forge == GITHUB:
        return
    environment = settings.environment()
    environment.update(dict.fromkeys(QUALIFIED_CONTEXT_VARIABLES, ""))
    environment.update(TAUCETI_PROJECT_STATE=str(project.state_root), TAUCETI_PROJECT_KEY=project.key)
    os.environ.update(environment)
    os.environ.setdefault("TAUCETI_FORGEJO_ORIGIN", reference.forge.url)
    os.environ.setdefault("TAUCETI_FORGEJO_REPO", reference.name)


from .cli_flags import host_doctor_invocation as _host_doctor_invocation

# `tauceti doctor --host` checks only this host, so a broken tauceti.toml or $TAUCETI_CONF must not
# stop it here. It is recognised before the bootstrap (cli_flags.py), which it skips; cli.main()
# refuses to run anything else without the bootstrap.
HOST_DOCTOR = _host_doctor_invocation()

try:
    if not HOST_DOCTOR:
        _bootstrap_worker_project()
except (ValueError, OSError) as _configuration_error:
    import sys

    print(f"tauceti: {_configuration_error}", file=sys.stderr)
    raise SystemExit(2) from None

# stdlib re-exports for the historical single-module surface (a few tests read tc.json, tc.time, …).
import json  # noqa: F401
import random  # noqa: F401
import subprocess  # noqa: F401
import sys  # noqa: F401
import time  # noqa: F401

from . import (
    agents,
    cli,
    config,
    constants,
    github,
    loop,
    oauth,  # noqa: F401 — a submodule attribute, deliberately not flattened below
    paths,
    quota,
    review_state,
    round,
    runtime_status,
    survey,
    transcript,
    tui,
    usage,
    work_units,
    worker_manager,
)

# Flatten each submodule's public + private top-level names into the package namespace, in
# dependency order, so the entire former single-module surface is reachable as tauceti_worker.<NAME>.
# `oauth` is deliberately absent: it is a self-contained credential-rotation module whose names
# (Provider, provider, expires_at) would collide with the pacer's. Reach it as tauceti_worker.oauth.
_MODULES = (
    paths,
    constants,
    config,
    github,
    quota,
    review_state,
    survey,
    round,
    runtime_status,
    transcript,
    usage,
    agents,
    work_units,
    loop,
    worker_manager,
    tui,
    cli,
)
for _m in _MODULES:
    for _k, _v in vars(_m).items():
        if not _k.startswith("__"):
            globals()[_k] = _v
del _m, _k, _v
