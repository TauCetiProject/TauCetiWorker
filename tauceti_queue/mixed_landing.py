"""Primary/follower operations for the existing mixed queue and publication outbox."""

from __future__ import annotations

import http.client
import re
import subprocess
import urllib.error
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from tauceti_tools.forge import ForgeError, Forgejo

from . import chain
from .forgejo_git import ForgejoGitSource
from .mixed_profile import credential
from .stage1_mirror import MainMirror

# The main writer's reads use the Git transport timeout, its API reads (`current_user` and the
# repository identity checks around each `git ls-remote` of main) included. On 10 and 11 Dec 2026
# Forgejo answered TauCeti ref reads in 15 to 60 s while busy. Each main synchronization (`mixed-sync`)
# attempt then failed about 33 s in, when the 30 s API client gave up on its `git/refs` read of main
# before or after the push (that read is now a `git ls-remote`, `ForgejoGitSource._remote_refs`), so
# a landing took 9 to 12 attempts and 63 to 107 minutes to reach Forgejo. The writer
# serves only that synchronization and the Forgejo-primary preflight, where waiting beats retrying.
WRITER_TIMEOUT = 120

# Transport errors whose cause `transport_cause` describes. `Forgejo.request` and
# `ForgejoGitSource._git` raise their own errors `from None`, which keeps the original as
# `__context__` but drops it from the message.
_TRANSPORT = (OSError, urllib.error.URLError, http.client.HTTPException, subprocess.TimeoutExpired)
_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>]*")


class MainWriter(ForgejoGitSource):
    def __init__(self, identity, clone, token_file, actor_id):
        token = credential(token_file)
        client = Forgejo(identity.repository.forge, token=token, timeout=WRITER_TIMEOUT)
        super().__init__(identity, client, clone, token=token, timeout=WRITER_TIMEOUT)
        self.actor_id = actor_id

    def check_actor(self):
        actor = self.client.current_user()
        if type(actor.get("id")) is not int or actor["id"] != self.actor_id:
            raise ValueError("Forgejo main writer differs from its configured native actor ID")


def configure(registry):
    value = registry.profile.raw.get("mirror")
    if isinstance(value, dict) and "approved_caller" in value:
        raise ValueError("remove mirror.approved_caller; mirror checks use the trusted GitHub main base")
    if not isinstance(value, dict) or set(value) != {
        "forgejo_token_file",
        "forgejo_writer_id",
        "github_credentials_dir",
    }:
        raise ValueError("mixed admission requires separate main writer and mirror roles")
    writer = value["forgejo_writer_id"]
    if type(writer) is not int or not 0 < writer < 2**63 or writer == registry.profile.publisher:
        raise ValueError("Forgejo main writer must be a separate configured native actor")
    for key in ("forgejo_token_file", "github_credentials_dir"):
        if not isinstance(value[key], str) or not Path(value[key]).is_absolute():
            raise ValueError("mirror credentials require explicit absolute paths")
    if registry.branch != "main":
        raise ValueError("mixed primary changes currently require protected main on both hosts")
    registry.native_main = MainWriter(registry.profile.forgejo, registry.clone, value["forgejo_token_file"], writer)
    registry.mirror = MainMirror(
        replace(registry.ci.ledger.policy, execution=registry.profile.github, execution_branch="main"),
        registry.clone,
        value["github_credentials_dir"],
    )


def tips(registry):
    """Fetch by bound source into disjoint local refs; never infer origin from a number."""
    found = {}
    for name, source, repository in (
        ("github", registry.github, registry.repository),
        ("forgejo", registry.native, registry.profile.forgejo.repository.name),
    ):
        ref = "refs/tauceti-queue/source-main/" + name
        source.fetch_refs(repository, [f"+refs/heads/{registry.branch}:{ref}"])
        found[name] = chain.resolve_commit(registry.clone, ref)
    return found


def preflight(registry, expected, candidate):
    registry.check_native()
    registry.check_writer()
    registry.check_github()
    if registry.primary == "forgejo":
        check_actor = getattr(registry.native_main, "check_actor", None)
        if check_actor is not None:
            check_actor()
        current = tips(registry)
        if current != {"github": expected, "forgejo": expected}:
            raise ValueError("repair main synchronization before the next Forgejo-primary landing")
        registry.mirror.preflight(registry.native, expected, candidate, current["github"])


def _reason(error, depth=0):
    name = type(error).__name__
    if isinstance(error, subprocess.TimeoutExpired):
        # Its message quotes the Git command line, repository URL included.
        return f"{name}: timed out after {error.timeout:g} s"
    if isinstance(error, urllib.error.URLError):
        reason = error.reason
        if isinstance(reason, BaseException) and depth < 3:
            return f"{name}: {_reason(reason, depth + 1)}"
        return f"{name}: {reason}"
    if isinstance(error, OSError) and error.errno is not None and error.strerror:
        # Not `str(error)`, which can carry a file name.
        return f"{name}: [Errno {error.errno}] {error.strerror}"
    text = str(error)
    return f"{name}: {text}" if text else name


def transport_cause(error, secrets=()):
    """The exception type and reason of the transport failure behind `error`, or "".

    URLs and the given secrets are redacted: a URL can carry credentials, and the result goes to
    the journal and the outbox history."""
    seen = 0
    while error is not None and seen < 8 and not isinstance(error, _TRANSPORT):
        error, seen = error.__cause__ or error.__context__, seen + 1
    if not isinstance(error, _TRANSPORT):
        return ""
    text = _URL.sub("<url>", " ".join(_reason(error).split()))
    for secret in secrets:
        if isinstance(secret, str) and secret:
            text = text.replace(secret, "<redacted>")
    return text[:200]


@contextmanager
def _step(registry, step):
    """Name the synchronization step and the transport cause in a forge error's message, which is
    all the controller records of an outbox failure. The error keeps its type and attributes."""
    try:
        yield
    except ForgeError as error:
        secrets = (getattr(source, "_token", None) for source in (registry.native, registry.native_main))
        cause = transport_cause(error, tuple(secrets))
        message = str(error) + (f" ({cause})" if cause else "") + " while " + step
        error.args = (message, *error.args[1:])
        raise


def synchronize(registry):
    registry.check_native()
    registry.check_writer()
    with _step(registry, "checking GitHub"):
        registry.check_github()
    with _step(registry, "reading main tips"):
        current = tips(registry)
    primary = current[registry.primary]
    if registry.primary == "forgejo":
        with _step(registry, "publishing GitHub main"):
            registry.mirror.publish(registry.native, primary, current["github"])
    elif current["forgejo"] != primary:
        old = current["forgejo"]
        if not chain.is_ancestor(registry.clone, old, primary):
            raise ValueError("Forgejo follower diverged or is ahead; preserve both histories")
        check_actor = getattr(registry.native_main, "check_actor", None)
        if check_actor is not None:
            with _step(registry, "checking the Forgejo main writer"):
                check_actor()
        with _step(registry, "fast-forwarding Forgejo main"):
            result = registry.native_main.fast_forward(
                registry.profile.forgejo.repository.name, registry.branch, old, primary
            )
        if not result.ok:
            raise ValueError("Forgejo follower refused its expected-old fast-forward")
    with _step(registry, "confirming main tips"):
        confirmed = tips(registry)
    if confirmed != {"github": primary, "forgejo": primary}:
        raise ValueError("main synchronization has not yet been confirmed; reconcile from the current primary")
    result = {"primary": registry.primary, "generation": registry.generation, "main": primary}
    registry.store.set_setting("mixed:last_sync", result, "queue mirror", registry.controller.clock())
    return result
