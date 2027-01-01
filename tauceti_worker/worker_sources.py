"""Worker source selection and per-source runtime bindings.

Each selected unit runs through its original source. The GitHub worker keeps
its existing paths. Other sources use qualified state below that same worker.
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import hashlib
import json
import os
import shlex
import shutil
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from tauceti_tools.ci_candidate import RepositoryIdentity
from tauceti_tools.forge import GITHUB, Forge, RepositoryRef

from .config import Die, SourceUnavailable
from .constants import TAUCETI

_selected = contextvars.ContextVar("worker_source", default=None)
_deferred = contextvars.ContextVar("deferred_worker_source", default=None)


def current():
    return _selected.get()


def bound():
    """The source the round is bound to: the active one, else a native source whose activation
    multi_source has deferred (deferred_activation), which is the round's all the same."""
    source = current()
    return _deferred.get() if source is None else source


@contextlib.contextmanager
def deferring(source):
    """Name `source` as the round's while its activation is deferred."""
    marker = _deferred.set(source)
    try:
        yield
    finally:
        _deferred.reset(marker)


def repository_url(name=TAUCETI):
    source = current()
    return (
        source.repository
        if source and name == TAUCETI
        else RepositoryRef(source.repository.forge if source else GITHUB, name)
    ).url


def canonical_mathematics_source():
    """The enrolled TauCeti content repositories, with native identity checked too."""
    source = current()
    if source is None:
        return repository_url().lower() == "https://github.com/taucetiproject/tauceti"
    return (
        source.repository.key == "forgejo:https://git.taucetiproject.org/taucetiproject/tauceti"
        and source.identity.native_id == 1
    )


def activity_repository():
    """The activity report's key for the selected TauCeti repository; Forgejo keys name their forge."""
    source = current()
    return source.repository.key if source else TAUCETI


def pull_url(number):
    source = current()
    return (source.repository if source else RepositoryRef(GITHUB, TAUCETI)).pull_url(number)


def resolve_selection(github, forgejo, new_pr_forge=None):
    """Validate the source switches shared by direct and managed workers."""
    if not github and not forgejo:
        raise Die("enable at least one source with --github or --forgejo")
    requested = "both" if github and forgejo else "github" if github else "forgejo"
    destination = new_pr_forge or "github"
    if destination not in ("github", "forgejo"):
        raise Die("new PR forge must be github or forgejo")
    if requested != "both" and destination != requested and new_pr_forge is not None:
        raise Die("the new PR forge must be among the selected forges")
    return requested, destination


def resolve_preference(requested, prefer_forge=None):
    """Validate a forge preference: which selected forge a both-forge worker offers first."""
    if prefer_forge is None:
        return None
    if prefer_forge not in ("github", "forgejo"):
        raise Die("preferred forge must be github or forgejo")
    if requested not in ("both", prefer_forge):
        raise Die("the preferred forge must be among the selected forges")
    return prefer_forge


def configure(args):
    github = getattr(args, "github", None)
    forgejo = getattr(args, "forgejo", None)
    legacy = getattr(args, "forges", None)
    if legacy is not None and (github is not None or forgejo is not None):
        raise Die("choose --github/--forgejo switches or the legacy --forges selector")
    if legacy is not None:
        if legacy not in ("github", "forgejo", "both"):
            raise Die("worker forges must be github, forgejo or both")
        github, forgejo = legacy in ("github", "both"), legacy in ("forgejo", "both")
    else:
        # Public invocations opt in with flags. Inherited runtime state or a
        # project configuration must never turn an ordinary worker into a trial.
        github = True if github is None else github
        forgejo = False if forgejo is None else forgejo
    requested, destination = resolve_selection(github, forgejo, getattr(args, "new_pr_forge", None))
    if (getattr(args, "pr", None) or os.environ.get("TAUCETI_PR", "").strip()) and requested == "both":
        raise Die("numeric --pr targets need one source: use --no-github --forgejo or --no-forgejo")
    if (
        "TAUCETI_FORGEJO_TOKEN_FILE" not in os.environ
        and TAUCETI.lower() == "taucetiproject/tauceti"
        and os.environ.get("TAUCETI_FORGEJO_ORIGIN", "https://git.taucetiproject.org")
        == "https://git.taucetiproject.org"
    ):
        os.environ["TAUCETI_FORGEJO_TOKEN_FILE"] = str(Path.home() / ".config/tauceti-forgejo/worker-token")
    from .source_identity import adopted_author_ids

    try:
        adopted_author_ids()
    except ValueError as error:
        raise Die(str(error)) from None
    preference = resolve_preference(requested, getattr(args, "prefer_forge", None))
    os.environ["TAUCETI_WORKER_FORGES"] = requested
    os.environ["TAUCETI_NEW_PR_FORGE"] = destination
    if preference is None:
        os.environ.pop("TAUCETI_PREFER_FORGE", None)
    else:
        os.environ["TAUCETI_PREFER_FORGE"] = preference
    if getattr(args, "review_first", False):
        os.environ["TAUCETI_REVIEW_FIRST"] = "1"
    else:
        os.environ.pop("TAUCETI_REVIEW_FIRST", None)


def selection_arguments():
    """Carry the parent's explicit selection into isolated loop children."""
    selected = os.environ.get("TAUCETI_WORKER_FORGES", "github")
    arguments = [
        "--github" if selected in ("github", "both") else "--no-github",
        "--forgejo" if selected in ("forgejo", "both") else "--no-forgejo",
    ]
    destination = os.environ.get("TAUCETI_NEW_PR_FORGE", "github")
    if selected == "both" or selected == destination:
        arguments += ["--new-pr-forge", destination]
    if preference := os.environ.get("TAUCETI_PREFER_FORGE"):
        arguments += ["--prefer-forge", preference]
    if os.environ.get("TAUCETI_REVIEW_FIRST") == "1":
        arguments += ["--review-first"]
    return arguments


def enabled():
    return current() is None and os.environ.get("TAUCETI_WORKER_FORGES", "github") != "github"


def native_source(cfg):
    from tauceti_tools.forge import Forgejo

    from .forgejo_worker import ForgejoWorkerSource

    origin = os.environ.get("TAUCETI_FORGEJO_ORIGIN")
    canonical = TAUCETI.lower() == "taucetiproject/tauceti"
    if not origin and canonical:
        origin = "https://git.taucetiproject.org"
    if not origin:
        raise Die("set TAUCETI_FORGEJO_ORIGIN for the worker's Forgejo source")
    repository = RepositoryRef(Forge("forgejo", origin), os.environ.get("TAUCETI_FORGEJO_REPO", TAUCETI))
    raw_id = os.environ.get("TAUCETI_FORGEJO_REPOSITORY_ID")
    if raw_id is None and repository.key == "forgejo:https://git.taucetiproject.org/taucetiproject/tauceti":
        raw_id = "1"
    if raw_id is None or not raw_id.isascii() or not raw_id.isdigit() or int(raw_id) < 1:
        raise Die("set TAUCETI_FORGEJO_REPOSITORY_ID to the expected native repository ID")
    path = os.environ.get("TAUCETI_FORGEJO_TOKEN_FILE")
    if path is None and canonical and repository.forge.url == "https://git.taucetiproject.org":
        path = str(cfg.home / ".config/tauceti-forgejo/worker-token")
    if path is None:
        raise Die("set TAUCETI_FORGEJO_TOKEN_FILE to a private Forgejo credential file")
    from tauceti_tools.git_credentials import read_private_token

    try:
        token = read_private_token(Path(path))
    except FileNotFoundError:
        token = None
        path = None
    except (OSError, ValueError):
        raise Die("the Forgejo worker credential file is unavailable or has unsafe permissions") from None
    from .paths import ensure_ssl_cert_file

    ensure_ssl_cert_file()
    source = ForgejoWorkerSource(
        RepositoryIdentity(repository, int(raw_id)),
        Forgejo(repository.forge, token=token),
        token_file=Path(path) if path else None,
    )
    source.shared_inventory = True
    return source


def forgejo_identity():
    """The native user ID the selected Forgejo source must act as, or None when none is configured.

    Returned in canonical form (`0017` is user `17`), as Forgejo and the source's actor spell it.
    """
    expected = os.environ.get("TAUCETI_FORGEJO_USER_ID")
    if os.environ.get("TAUCETI_WORKER_FORGES", "github") == "github" or not expected:
        return None
    if not expected.isascii() or not expected.isdigit() or int(expected) < 1:
        raise Die("TAUCETI_FORGEJO_USER_ID must be a native Forgejo user ID")
    return str(int(expected))


def verify_forgejo_identity():
    """Ask the Forgejo source which account its credential belongs to, once; True once it answers
    as the configured user, False when the check went unanswered, None without a configured user.

    A wrong user raises `Halted`. HTTP 401 and HTTP 403 raise `AuthenticationWait`: Forgejo answers
    `GET /user` with 403 for a suspended, login-prohibited or unactivated account and for a token
    without `read:user`, and the response message that tells them apart does not reach `ForgeError`,
    so a 403 waits for the credential or account to be fixed instead of halting. An unavailable
    binding or forge is left to discovery, which reports the source unavailable.
    """
    from types import SimpleNamespace

    from tauceti_tools.forge import ForgeError

    from .config import AuthenticationWait
    from .identity import FORBIDDEN, INVALID_CREDENTIALS

    expected = forgejo_identity()
    if expected is None:
        return None
    try:
        source = native_source(SimpleNamespace(home=Path.home()))
    except (Die, ValueError, OSError):
        return False
    origin = source.repository.forge.url
    if source.anonymous_discovery:
        raise Die(f"no Forgejo credential for user {expected} at {origin}; set TAUCETI_FORGEJO_TOKEN_FILE")
    try:
        row = source.api.current_user()
    except ForgeError as error:
        if error.status == 401:
            raise AuthenticationWait(
                INVALID_CREDENTIALS,
                f"Forgejo {origin} rejected the credential for user {expected} (HTTP 401); issue a new token",
                forge="forgejo",
            ) from None
        if error.status == 403:
            raise AuthenticationWait(
                FORBIDDEN,
                f"Forgejo {origin} refused the account behind user {expected}'s credential (HTTP 403): suspended, "
                "prohibited from login or not activated, or the token lacks read:user",
                forge="forgejo",
            ) from None
        return False
    if str(row["id"]) != expected:
        raise _forgejo_mismatch(origin, expected, row["login"], row["id"])
    return True


def _forgejo_mismatch(origin, expected, login, user_id):
    from .config import Halted
    from .identity import IDENTITY_MISMATCH

    return Halted(
        IDENTITY_MISMATCH,
        f"Forgejo {origin}: expected user {expected}, but the credential belongs to {login} "
        f"(user {user_id}); point TAUCETI_FORGEJO_TOKEN_FILE at a token for user {expected}",
        forge="forgejo",
    )


def source_config(cfg, source):
    from .review_state import shared_index_root

    suffix = hashlib.sha256(
        json.dumps({"repository": source.repository.key, "id": source.identity.native_id}, sort_keys=True).encode()
    ).hexdigest()[:24]
    state = cfg.state / "sources" / suffix
    return dataclasses.replace(
        cfg,
        state=state,
        checkout=state / "checkout",
        store_dir=cfg.store_dir / "sources" / suffix,
        sbcache=state / "cache/scoreboard",
        logdir=cfg.logdir / "sources" / suffix,
        review_index=shared_index_root(),
    )


@contextlib.contextmanager
def activate(source, cfg):
    """Bind a single round's subprocesses without persisting credentials."""
    from tauceti_tools.git_credentials import scoped_git_environment

    source.validate_binding()
    actor = source.authenticated_actor()
    if actor is None:
        raise SourceUnavailable("the Forgejo worker identity is unavailable")
    # The round's check may have gone unanswered, or the token file may have changed since; the
    # actor that executes is the one bound below, and source_cli enforces this ID in subprocesses.
    expected = forgejo_identity()
    if expected is not None and actor.principal.native_id != expected:
        from .identity import halt_file, write_halt

        halt = _forgejo_mismatch(source.repository.forge.url, expected, actor.login, actor.principal.native_id)
        write_halt(halt_file(), halt)
        raise halt
    original = dict(os.environ)
    marker = _selected.set(source)
    operator_file = token_file = source.token_file
    credential_cleanup = contextlib.ExitStack()
    try:
        if expected is not None and source.token_file is not None:
            # Git's helper and source subprocesses read their token file on each use. Give them the
            # token verified above, so a file replaced during the round is never presented; the
            # source's own `gh` subprocesses (source_cli.execute) read `source.token_file`.
            token_file = source.token_file = credential_cleanup.enter_context(_verified_token_copy(source.api._token))
        directory = cfg.state / "bin"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        real_gh = original.get("TAUCETI_REAL_GH") or shutil.which("gh")
        wrapper = directory / "gh"
        wrapper.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' -P -m tauceti_worker.source_cli "$@"\n')
        wrapper.chmod(0o700)
        source.write_cli_configuration(cfg.state / "gh-project.toml")
        claim_wrapper = directory / "claim-source"
        claim_wrapper.write_text(
            "#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' -P -m tauceti_worker.source_claims "$@"\n'
        )
        claim_wrapper.chmod(0o700)
        env = scoped_git_environment(source.repository.forge, token_file=token_file, purpose="workspace")
        from tauceti_tools.forge import Incomplete

        from .source_identity import SourceActor

        profile = source.api.request("GET", "user")
        # Commits carry the live profile's login; the shared actor answer may predate a rename.
        try:
            current = SourceActor.from_native(source.repository.forge, profile)
        except (Incomplete, ValueError, TypeError, AttributeError):
            raise SourceUnavailable("the Forgejo worker identity is unavailable") from None
        if current.principal.native_id != actor.principal.native_id:
            raise SourceUnavailable("native commit author changed")
        actor = current
        email = profile.get("email") or ""
        if profile.get("hide_email") or "@" not in email or any(character.isspace() for character in email):
            email = actor.login + "@noreply." + urlsplit(source.repository.forge.url).hostname
        for role in ("AUTHOR", "COMMITTER"):
            env[f"GIT_{role}_NAME"] = actor.login
            env[f"GIT_{role}_EMAIL"] = email
        count = int(env["GIT_CONFIG_COUNT"])
        for index, (key, value) in enumerate((("user.name", actor.login), ("user.email", email)), count):
            env[f"GIT_CONFIG_KEY_{index}"] = key
            env[f"GIT_CONFIG_VALUE_{index}"] = value
        env["GIT_CONFIG_COUNT"] = str(count + 2)
        # Keep provider and worker settings while replacing inherited Git credentials.
        for key in list(os.environ):
            if key.startswith("GIT_CONFIG_") or key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
                os.environ.pop(key, None)
        os.environ.update(env)
        os.environ.update(
            TAUCETI_SOURCE_BINDING=json.dumps(source.identity.record(), sort_keys=True),
            TAUCETI_SOURCE_STATE=str(cfg.state),
            TAUCETI_SOURCE_CLAIM_NONCE=uuid.uuid4().hex,
            TAUCETI_SOURCE_PYTHON=sys.executable,
            TAUCETI_SOURCE_GH_CONF=str(cfg.state / "gh-project.toml"),
            TAUCETI_FORGEJO_TOKEN_FILE=str(token_file),
            TAUCETI_FORGEJO_ORIGIN=source.repository.forge.url,
            TAUCETI_FORGEJO_USER_ID=actor.principal.native_id,
            TAUCETI_PUSH_REMOTE=source.repository.clone_url,
            TAUCETI_CLAIM_SH=str(claim_wrapper),
            TAUCETI_REAL_GH=real_gh or "",
            GH_REPO=source.repository.forge.url.removeprefix("https://") + "/" + source.repository.name,
            PATH=str(directory) + os.pathsep + original.get("PATH", ""),
        )
        from .paths import self_env

        os.environ.update(self_env())
        yield
    finally:
        os.environ.clear()
        os.environ.update(original)
        _selected.reset(marker)
        source.token_file = operator_file
        credential_cleanup.close()


@contextlib.contextmanager
def _verified_token_copy(token):
    """A private copy of `token` in its own directory, readable as source subprocesses read credentials.

    That reader refuses a symlinked or untrusted-writable ancestor, so the directory sits under the
    resolved system temporary directory, and the copy is read back the same way before use.
    """
    import subprocess
    import tempfile

    from tauceti_queue.control_policy_file import read_control_policy

    directory = Path(tempfile.mkdtemp(prefix="tauceti-forgejo-", dir=os.path.realpath(tempfile.gettempdir())))
    path = directory / "token"
    guardian = None
    try:
        try:
            # Start before writing the credential. The only writer of this pipe is the owner, so
            # EOF also arrives after SIGKILL. A separate session survives a signal to its group.
            guardian = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-c",
                    "import shutil, sys; sys.stdin.buffer.read(1); shutil.rmtree(sys.argv[1], ignore_errors=True)",
                    str(directory),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                env={},
            )
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, "w") as stream:
                stream.write(token)
            read_control_policy(path)
        except (OSError, ValueError):
            raise SourceUnavailable("no private directory can hold the verified Forgejo credential") from None
        yield path
    finally:
        if guardian is not None:
            with contextlib.suppress(OSError):
                guardian.stdin.close()
            try:
                guardian.wait(timeout=5)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    guardian.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    guardian.wait(timeout=1)
        shutil.rmtree(directory, ignore_errors=True)


@contextlib.contextmanager
def shared_github_environment(*, required=True):
    """Use existing GitHub credentials only for shared GitHub coordination/tools."""
    import subprocess

    from tauceti_tools.git_credentials import scoped_git_environment

    account = os.environ.get("TAUCETI_GITHUB_ACCOUNT")
    if account:
        # pin_github_account verified GH_TOKEN for this account at the start of the round.
        pinned = os.environ.get("_TAUCETI_PINNED_GITHUB_ACCOUNT", "").lower() == account.lower()
        token = os.environ.get("GH_TOKEN") if pinned else ""
        if not token and required:
            raise SourceUnavailable(f"the verified GitHub credential for {account} is unavailable")
    else:
        gh = os.environ.get("TAUCETI_REAL_GH") or shutil.which("gh")
        if not gh and required:
            raise SourceUnavailable("shared GitHub credentials unavailable")
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        if not token and gh:
            credential = subprocess.run(
                [gh, "auth", "token", "--hostname", "github.com"], capture_output=True, text=True
            )
            if (credential.returncode or not credential.stdout.strip()) and required:
                raise SourceUnavailable("shared GitHub credentials unavailable")
            token = credential.stdout.strip() if credential.returncode == 0 else ""
    original = dict(os.environ)
    marker = _selected.set(None)
    try:
        env = (
            scoped_git_environment(GITHUB, token, purpose="workspace")
            if token
            else {
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_NO_LAZY_FETCH": "0",
            }
        )
        for key in list(os.environ):
            if key.startswith(("GIT_CONFIG_", "TAUCETI_SOURCE_", "TAUCETI_FORGEJO_")) or key in (
                "GH_REPO",
                "TAUCETI_CLAIM_SH",
            ):
                os.environ.pop(key, None)
        os.environ.update(env)
        # The real GitHub CLI must also be used by subprocesses.
        native_bin = str(Path(original.get("TAUCETI_SOURCE_STATE", "/nonexistent")) / "bin")
        os.environ["PATH"] = os.pathsep.join(
            part for part in original.get("PATH", "").split(os.pathsep) if part != native_bin
        )
        yield
    finally:
        os.environ.clear()
        os.environ.update(original)
        _selected.reset(marker)
