"""The queue service's HTTP surface: health, status, the Bors-compatible feeds, the webhook and the
worker and admin endpoints.

`create_server(controller, config)` returns a stdlib `ThreadingHTTPServer` (one thread per request,
daemon threads) that shares the one `Controller` object with the controller loop running in the
same process. Routes:

    GET  /                                            an HTML page saying Bors is retired (the queue is gerat) and where the
                                                      queue's live views are (also `/repositories/<n>`)
    GET  /batches/<id>                                302 to the batch's live view (RETIRED_BATCH_URL)
    GET  /health/                                     200 once the process serves
    GET  /status                                      the controller's status JSON plus the service's
                                                      revision, start time, GitHub client counters,
                                                      webhook counters and the identity cache
    GET  /status/summary                              the sections the monitoring publisher reads,
                                                      waiting at most HEALTHZ_LOCK_WAIT_SECONDS for
                                                      the controller lock (else the last snapshot)
    GET  /repositories/<n>/active-batches?base=..     tauceti-bors.observation/v1 (feeds.py)
    GET  /repositories/<n>/candidates?base=..         tauceti-bors.candidates/v1 (feeds.py)
    POST /webhook/github                              HMAC-verified GitHub deliveries (webhook.py)
    POST /tasks/claim                                 worker endpoints: JSON bodies, authenticated by
    POST /tasks/<id>/renew                            a GitHub token in `Authorization: Bearer`,
    POST /tasks/<id>/result                           resolved to a login through `GET /user` (or a
                                                      co-located worker's `local_worker_bearer`,
                                                      signed with the App key, for these alone)
    POST /admin/settings                              same bearer scheme; the controller checks the
    POST /admin/urgent                                caller's repository-admin permission
    POST /admin/emergency                             `{"repo", "pr", "reason"}`: an emergency request
    POST /admin/emergency-cancel                      `{"repo", "pr"}`: its withdrawal
    POST /admin/seed-outputs                          `{"batch_id", "revision", "toolchain", "artifacts", "note"}`:
                                                      list an operator's published verified build for a batch
    POST /admin/revoke-identity                       `{"login": ...}`: forget the cached identity
                                                      and admin answers for a login
    POST /bump-push                                   a listed worker's Mathlib bump repair, pushed to
                                                      its `bump-mathlib/` branch with the App after
                                                      the checks of `bump_push.py` (GitHub only)

`/admin/settings` takes one JSON object `{"<setting>": <value>, ...}` whose keys are any of the
controller's `DEFAULT_SETTINGS`, each value of the type of that setting's initial value.

The controller methods behind them: `status()`, `handle_event`, `claim_task(worker_identity,
github_login)`, `renew_task(task_id, worker_identity, github_login, body)`, `submit_task(task_id,
worker_identity, github_login, body)`, `update_settings(github_login, settings)`, `mark_urgent(repo,
pr, actor)`, `request_emergency(repo, pr, actor, surface=, reason=)`, `cancel_emergency(repo, pr,
actor, surface=)`, and the `feeds.FeedSource` reads. A controller may raise `PermissionError` (403),
`LookupError` (404) or `ValueError` (400); anything else is a 500 with the traceback logged.
"""

from __future__ import annotations

import dataclasses
import hashlib
import inspect
import json
import logging
import pathlib
import re
import sqlite3
import sys
import threading
import time
import traceback
import urllib.parse
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import feeds, github_app, webhook
from .ports import GitHubUnavailable
from .source_authority import (
    NativeQueueAuthority,
    SourceAccessDenied,
    SourceAuthorityUnavailable,
    principal_key,
)
from .stale_cache import MAX_AGE_SECONDS, StaleCache
from .task_identity import TASK_SCHEMA, TaskBinding

log = logging.getLogger("tauceti_queue.server")

MAX_BODY = 25 * 1024 * 1024
SOURCE_BODY_DEADLINE_SECONDS = 10.0
REPOSITORY_ROUTE = re.compile(r"^/repositories/(\d+)/(active-batches|candidates)$")
REPOSITORY_ROOT = re.compile(r"^/repositories/\d+/?$")
BATCH_PAGE = re.compile(r"^/batches/(\d{1,12})/?$")
# The public live views. `bors.taucetiproject.org` (the queue's old name; `gerat.taucetiproject.org`
# is its new one) still serves the Bors-compatible feeds that
# TauCetiReview, the workers and scripts read, so it cannot redirect wholesale; a person (or an
# agent) who opens the hostname itself, or a Bors-style batch link, is told where to look instead.
LIVE_QUEUE_URL = "https://taucetiproject.org/ci/#queue"
RETIRED_BATCH_URL = "https://taucetiproject.org/ci/#queue?batch={id}"
FEED_HELP_LINK = f'<{LIVE_QUEUE_URL}>; rel="help"'
RETIRED_PAGE = f"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>gerat, the Tau Ceti merge queue (Bors is retired)</title>
<h1>gerat, the Tau Ceti merge queue</h1>
<p><strong>Bors is retired.</strong> Tau Ceti no longer runs bors-ng. Pull requests to
<a href="https://github.com/TauCetiProject/TauCeti">TauCetiProject/TauCeti</a> land through
Tau Ceti's own AI merge queue, gerat, which this host serves. <code>bors.taucetiproject.org</code>
is its old name; <code>gerat.taucetiproject.org</code> is the new one.</p>
<ul>
<li>Live queue and batches: <a href="{LIVE_QUEUE_URL}">{LIVE_QUEUE_URL}</a></li>
<li>One pull request's progress, readable without JavaScript:
<code>https://ci-data.taucetiproject.org/queue/pr/&lt;number&gt;</code></li>
<li>A pull request whose AI review is green on its current head is admitted without any command.</li>
<li>Commands are comments starting with <code>gerat</code>: a repository admin's <code>gerat r+</code>
approves changes to human-owned paths, and <code>gerat r-</code> withdraws an approval. The old
<code>bors</code> spelling still works, but please use <code>gerat</code>. <code>try</code> and
<code>retry</code> are not supported.</li>
<li>A pull request in a staging batch lands as the revision that was approved. Commits pushed after
that do not land with it.</li>
</ul>
<p>The JSON feeds under <code>/repositories/1/</code> keep their Bors-compatible format for the tools
that read them.</p>
</html>
""".encode()
TASK_ROUTE = re.compile(r"^/tasks/([A-Za-z0-9_.:-]+)/(renew|result|release|checkpoint)$")
# `ControllerError.code` (tauceti_queue/controller.py) to HTTP status.
ERROR_STATUS = {
    "unknown-task": 404,
    "unknown-claim": 404,
    "unknown-repository": 404,
    "unknown-pr": 404,
    "unknown-setting": 400,
    "claim-expired": 409,
    "claim-superseded": 409,
    "version-mismatch": 409,
    "not-authorized": 403,
    "stale-head": 409,
    "push-refused": 422,
}


def error_status(code: str) -> int:
    if code in ERROR_STATUS:
        return ERROR_STATUS[code]
    if code.startswith("unknown-"):
        return 404
    return 400


def _jsonable(value):
    """Controller results as JSON: dataclass-like records expose `to_dict`."""
    if hasattr(value, "to_dict"):
        return value.to_dict()
    return value


@dataclasses.dataclass
class ServerConfig:
    webhook_secret: bytes
    repositories: dict[int, str]
    adapter: object  # github_adapter.GitHubAdapter (or a fake in tests)
    host: str = "127.0.0.1"
    port: int = 8080
    review_app_id: int | None = webhook.REVIEW_APP_ID
    revision: str = ""
    auth_cache_seconds: float = 6 * 3600.0
    clock: Callable[[], float] = time.time
    # Where the bearer identities and admin answers are kept across restarts (`Store`); the
    # controller's store when None and the controller has one.
    store: object | None = None
    identity_max_age_seconds: float = MAX_AGE_SECONDS
    # How often the background thread asks GitHub again about cached answers older than
    # `auth_cache_seconds`; 0 disables it.
    identity_revalidate_seconds: float = 300.0
    native_webhooks: bool = False
    prebound_socket: object | None = dataclasses.field(default=None, repr=False)
    # Logins whose bump repairs `POST /bump-push` pushes (`bump_push.py`); empty turns the route off.
    bump_push_logins: frozenset = frozenset()
    bump_push_source_url: Callable[[str], str] | None = None  # tests fetch from local repositories


def running_revision(package_dir: pathlib.Path | None = None) -> str:
    """The git SHA of the code this process runs, so a deployment can be verified from `/status`.

    Read once when the server starts: the release's baked `_revision.py` when present (each install
    bakes one into its own release directory), else `git rev-parse HEAD` in the package's checkout.
    Empty when neither answers.
    """
    from . import runtime

    revision = runtime.running_revision(package_dir or pathlib.Path(__file__).resolve().parent)
    return "" if revision.sha == "unknown" else revision.sha


class BearerAuth:
    """Resolve `Authorization: Bearer <GitHub token>` to a login, caching by token digest.

    The cache keeps expired entries: when `GET /user` cannot answer (a rate-limited 403, 5xx, a
    network error) the identity resolved earlier is served, so a quota outage does not log workers
    out of their claims. With a `store` the digests and logins (never the tokens) are persisted, so
    a restart during such an outage keeps them too. A 401 from GitHub still evicts the entry and
    refuses the token.

    A bearer of the form `github_app.local_worker_bearer` (a co-located repair worker holding the
    App's private key) is checked against the adapter's App credentials with no GitHub request and no
    cache entry, and resolves to the App's bot login (`local_worker_login`), which the controller
    trusts for claims and submissions and `_admin` refuses.
    """

    def __init__(
        self,
        adapter,
        *,
        ttl: float,
        clock: Callable[[], float],
        store=None,
        max_age: float = MAX_AGE_SECONDS,
    ) -> None:
        app_credentials = getattr(adapter, "app_credentials", None)
        credentials = app_credentials() if callable(app_credentials) else None
        self.local_credentials = credentials if isinstance(credentials, github_app.AppCredentials) else None
        self.local_login = (
            github_app.local_worker_login(self.local_credentials) if self.local_credentials is not None else None
        )
        self.clock = clock
        self.cache = StaleCache(
            adapter.user_for_token,
            ttl=ttl,
            clock=clock,
            logger=log,
            what="bearer identity",
            store=store,
            namespace="bearer",
            max_age=max_age,
            decode=lambda value: (str(value[0]), int(value[1])),
        )

    def revoke_login(self, login: str) -> int:
        """Forget every cached token that resolved to `login`; the number forgotten."""
        keys = self.cache.keys_where(lambda identity: identity[0] == login)
        return sum(self.cache.invalidate(key) for key in keys)

    def resolve(self, header: str | None) -> tuple[str, int] | None:
        if not header or not header.startswith("Bearer "):
            return None
        token = header[len("Bearer ") :].strip()
        if not token:
            return None
        if token.startswith(github_app.LOCAL_WORKER_PREFIX):
            if self.local_credentials is None or not github_app.verify_local_worker_bearer(
                self.local_credentials, token, self.clock()
            ):
                log.warning("refused a local-worker bearer that is stale or not signed by the App's key")
                return None
            return self.local_login, 0
        digest = hashlib.sha256(token.encode()).hexdigest()
        try:
            identity = self.cache.get(digest, token)
        except GitHubUnavailable as error:
            log.warning("bearer identity lookup failed with nothing cached for %s: %s", digest[:12], error)
            return None
        if identity is not None and self.local_login is not None and identity[0] == self.local_login:
            return None  # Only the App's key, never a GitHub token, speaks for the local worker login.
        return identity


HEALTHZ_LOCK_WAIT_SECONDS = 0.5
# `/status/summary`: the small sections `tauceti_queue.monitoring` reads every few seconds. The full
# document carries every open task's diagnostics and every waiting input (megabytes); the summary
# omits them and, like `/healthz`, never waits long for a reconciliation pass.
STATUS_SUMMARY_KEYS = (
    "schema",
    "generated_at",
    "repository",
    "canonical_branch",
    "canonical_sha",
    "service",
    "settings",
    "publication_enabled",
    "inference_hold",
    "head",
    "alerts",
    "stuck_heads",
    "snapshot",
    "stale_seconds",
)


class NativeBearerAuth:
    """One fresh source observation per request, with no retained bearer state."""

    def __init__(self, authority):
        self.authority = authority

    @staticmethod
    def token(header):
        if not isinstance(header, str) or not header.startswith("Bearer "):
            return None
        token = header[len("Bearer ") :].strip()
        return token if 0 < len(token) <= 4096 and all(33 <= ord(c) <= 126 for c in token) else None

    def resolve(self, header):
        token = self.token(header)
        if token is None:
            return None
        return self.authority.authenticate(token)


# How long one computed feed document answers identical feed requests while the ledger is unchanged,
# and how long one `/statistics` snapshot answers every request (`ResponseCache`).
FEED_CACHE_SECONDS = 2.0
STATISTICS_CACHE_SECONDS = 30.0


class ResponseCache:
    """Answers that one computation serves to every identical request for `ttl` seconds.

    A burst of identical requests computes once: the first holds the key's lock while it computes
    and the rest wait for it and take its answer (single flight). An answer is reused only while it
    is younger than `ttl`, measured from before its computation began, and, when `version` is given,
    only while `version()` returns what it returned just before that computation. A failed
    computation is not kept. Different keys compute concurrently."""

    def __init__(
        self,
        *,
        ttl: float,
        version: Callable[[], object] | None = None,
        clock: Callable[[], float] = time.monotonic,
        limit: int = 64,
    ) -> None:
        self.ttl = ttl
        self.version = version
        self.clock = clock
        self.limit = limit
        self._lock = threading.Lock()
        self._flights: dict[object, threading.Lock] = {}
        self._answers: dict[object, tuple[object, float, object]] = {}

    def get(self, key, compute: Callable[[], object]):
        with self._lock:
            flight = self._flights.setdefault(key, threading.Lock())
        with flight:
            version = self.version() if self.version is not None else None
            now = self.clock()
            with self._lock:
                kept = self._answers.get(key)
            if kept is not None and kept[0] == version and 0 <= now - kept[1] < self.ttl:
                return kept[2]
            value = compute()
            with self._lock:
                self._answers[key] = (version, now, value)
                while len(self._answers) > self.limit:
                    oldest = min(self._answers, key=lambda k: self._answers[k][1])
                    del self._answers[oldest]
                if len(self._flights) > 4 * self.limit:
                    for idle in [
                        k for k, lock in self._flights.items() if k not in self._answers and not lock.locked()
                    ]:
                        del self._flights[idle]
            return value


class FeedCache(ResponseCache):
    """The feed documents' `ResponseCache`, keyed on the request and the ledger's `PRAGMA data_version`.

    `data_version` is read on a connection of this cache's own, so it changes whenever any other
    connection (the controller's, another process's) commits. A request therefore never gets a
    document computed before a commit it follows, whatever the window; within the window it can
    only differ from a fresh one in `handoff.observed_at` (the time its computation began) and in
    what the controller holds outside the ledger (the canonical branch's tip that an attestation is
    checked against). An in-memory ledger has no second connection, so nothing is cached for it."""

    def __init__(self, path, *, ttl: float = FEED_CACHE_SECONDS, clock: Callable[[], float] = time.monotonic) -> None:
        self._connection = None
        self._connection_lock = threading.Lock()
        if path is not None and str(path) != ":memory:":
            self._connection = sqlite3.connect(
                "file:" + urllib.parse.quote(str(path)) + "?mode=ro",
                uri=True,
                isolation_level=None,
                check_same_thread=False,
            )
        super().__init__(ttl=ttl, version=self._data_version, clock=clock)

    def _data_version(self) -> int:
        with self._connection_lock:
            return int(self._connection.execute("PRAGMA data_version").fetchone()[0])

    def get(self, key, compute: Callable[[], object]):
        if self._connection is None:
            return compute()
        return super().get(key, compute)

    def close(self) -> None:
        with self._connection_lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None


def _accepts_wait(callable_: Callable[..., object]) -> bool:
    """Whether a status provider takes the `wait` keyword (`Controller.status`, `Service.status_document`)."""
    try:
        return "wait" in inspect.signature(callable_).parameters
    except (TypeError, ValueError):
        return False


class QueueHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self, address, handler, controller, config: ServerConfig, status: Callable[[], dict] | None = None
    ) -> None:
        self.source_authority = getattr(controller, "source_authority", None)
        candidate_ci = getattr(controller, "candidate_ci", None)
        if candidate_ci is not None:
            if (
                not isinstance(self.source_authority, NativeQueueAuthority)
                or self.source_authority.source != candidate_ci.ledger.policy.source
                or set(config.repositories.values()) != {self.source_authority.source.repository.name}
            ):
                raise ValueError("source-bound HTTP requires matching fresh native authority and repository")
        elif self.source_authority is not None:
            raise ValueError("native HTTP authority requires a source-bound controller")
        bound = config.prebound_socket
        super().__init__(address, handler, bind_and_activate=bound is None)
        if bound is not None:
            self.socket.close()
            self.socket = bound
            self.server_address = bound.getsockname()
            self.server_name, self.server_port = str(self.server_address[0]), self.server_address[1]
            self.server_activate()
        self.controller = controller
        self.config = config
        self.status_provider = status
        self.started_at = config.clock()
        self.receiver = (
            None
            if self.source_authority is not None
            else webhook.WebhookReceiver(
                controller,
                config.adapter,
                repositories=config.repositories.values(),
                review_app_id=config.review_app_id,
            )
        )
        self.native_receiver = None
        if self.source_authority is not None and config.native_webhooks:
            from .forgejo_webhook import ForgejoWebhookReceiver

            self.native_receiver = ForgejoWebhookReceiver(
                controller, self.source_authority.source, config.webhook_secret
            )
        store = config.store if config.store is not None else getattr(controller, "store", None)
        self.identity_store = store
        self.auth = (
            NativeBearerAuth(self.source_authority)
            if self.source_authority is not None
            else BearerAuth(
                config.adapter,
                ttl=config.auth_cache_seconds,
                clock=config.clock,
                store=store,
                max_age=config.identity_max_age_seconds,
            )
        )
        self.admins = (
            None
            if self.source_authority is not None
            else StaleCache(
                config.adapter.repository_admin,
                ttl=config.auth_cache_seconds,
                clock=config.clock,
                logger=log,
                what="admin",
                store=store,
                namespace="server-admin",
                max_age=config.identity_max_age_seconds,
                decode=bool,
            )
        )
        self.revision = config.revision or running_revision()
        self.poller = None  # the approval poller, set by `create_server(..., poller=)`
        self.bump_push = None
        if self.source_authority is None and config.bump_push_logins:
            from .bump_push import BumpPushService

            self.bump_push = BumpPushService(
                config.adapter,
                next(iter(config.repositories.values())),
                config.bump_push_logins,
                canonical_branch=lambda: str(getattr(controller, "canonical_branch", "") or "main"),
                **({"source_url": config.bump_push_source_url} if config.bump_push_source_url else {}),
            )
        self._revalidator_stop = threading.Event()
        self.feed_cache = FeedCache(getattr(getattr(controller, "store", None), "path", None))
        self.statistics_cache = ResponseCache(ttl=STATISTICS_CACHE_SECONDS)

    def handle_error(self, request, client_address) -> None:
        """A client that hangs up before its reply is written is one log line, not a traceback."""
        error = sys.exc_info()[1]
        if isinstance(error, BrokenPipeError | ConnectionResetError):
            log.info("client %s disconnected before its reply was written (%s)", client_address, type(error).__name__)
            return
        super().handle_error(request, client_address)

    def server_close(self) -> None:
        super().server_close()
        self.feed_cache.close()

    def identity_caches(self) -> list[StaleCache]:
        """The caches of GitHub's answers about callers: bearer identities, the server's admin
        answers and the controller's (`Controller.admins`) when it keeps one."""
        if self.source_authority is not None:
            return []
        caches = [self.auth.cache, self.admins]
        controller_admins = getattr(self.controller, "admins", None)
        if isinstance(controller_admins, StaleCache):
            caches.append(controller_admins)
        return caches

    def revalidate_identities(self) -> int:
        answered = 0
        for cache in self.identity_caches():
            try:
                answered += cache.revalidate_due()
            except Exception:  # noqa: BLE001 - the background pass must not die with one bad lookup
                log.error("identity revalidation failed:\n%s", traceback.format_exc())
        return answered

    def _revalidate_loop(self) -> None:
        interval = float(self.config.identity_revalidate_seconds)
        while not self._revalidator_stop.wait(interval):
            self.revalidate_identities()

    def serve_forever(self, poll_interval: float = 0.5) -> None:
        if self.source_authority is None and self.config.identity_revalidate_seconds > 0:
            threading.Thread(target=self._revalidate_loop, name="identity-revalidate", daemon=True).start()
        super().serve_forever(poll_interval)

    def shutdown(self) -> None:
        self._revalidator_stop.set()
        super().shutdown()

    def identity_status(self) -> dict:
        """`/status`'s `identities`: how many answers are cached and whether GitHub can be asked."""
        if self.source_authority is not None:
            return {
                "mode": "fresh-source",
                "source": self.source_authority.source.record(),
                "cached": 0,
                "admin_answers_cached": 0,
                "persisted": False,
            }
        auth = self.auth.cache.stats()
        caches = [cache.stats() for cache in self.identity_caches()]
        unavailable = [stats for stats in caches if stats["github_unavailable"]]
        retry_at = max((stats["retry_at"] for stats in unavailable), default=None)
        return {
            "cached": auth["entries"],
            "admin_answers_cached": sum(stats["entries"] for stats in caches[1:]),
            "persisted": self.identity_store is not None,
            "github_lookups_rate_limited": any(stats["rate_limited"] for stats in caches),
            "github_lookups_unavailable": bool(unavailable),
            "github_lookups_retry_at": feeds._iso(retry_at) if retry_at is not None else None,
            "last_lookup_error": next((stats["last_error"] for stats in unavailable), ""),
        }


class Handler(BaseHTTPRequestHandler):
    server: QueueHTTPServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - stdlib signature
        log.info("%s " + format, self.address_string(), *args)

    # -- helpers

    def _send(
        self, status: int, body: bytes, content_type: str = "application/json", extra: dict | None = None
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload, extra: dict | None = None) -> None:
        self._send(status, json.dumps(payload).encode(), extra=extra)

    def _error(self, status: int, message: str) -> None:
        self._json(status, {"error": message})

    def _read_body(self) -> bytes | None:
        length = int(self.headers.get("Content-Length") or 0)
        if length < 0 or length > MAX_BODY:
            if self.server.source_authority is not None:
                self.close_connection = True
            self._error(413, "body too large")
            return None
        if self.server.source_authority is None:
            return self.rfile.read(length) if length else b""
        deadline = time.monotonic() + SOURCE_BODY_DEADLINE_SECONDS
        chunks, remaining = [], length
        previous = self.connection.gettimeout()
        try:
            while remaining:
                budget = deadline - time.monotonic()
                if budget <= 0:
                    raise TimeoutError
                self.connection.settimeout(budget)
                chunk = self.rfile.read1(min(remaining, 64 * 1024))
                if not chunk:
                    self._error(400, "incomplete request body")
                    return None
                chunks.append(chunk)
                remaining -= len(chunk)
            return b"".join(chunks)
        except TimeoutError:
            self.close_connection = True
            self.connection.settimeout(previous)
            self._error(408, "native request body deadline exceeded")
            return None
        finally:
            self.connection.settimeout(previous)

    def _read_json(self) -> dict | None:
        body = self._read_body()
        if body is None:
            return None
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            self._error(400, "body is not JSON")
            return None
        if not isinstance(data, dict):
            self._error(400, "body must be a JSON object")
            return None
        return data

    def _call(self, action: Callable[[], object], *, headers: dict | None = None) -> None:
        """Run a controller action and map its outcome to a reply."""
        try:
            path = urllib.parse.urlsplit(self.path).path
            task_route = path == "/tasks/claim" or TASK_ROUTE.fullmatch(path)
            if self.server.source_authority is not None and self.command == "POST" and not task_route:
                # Authority reads precede this lock. Refuse a request that spent
                # too long waiting; never let cached or old evidence grant work.
                with self.server.controller._lock.priority():
                    access = self.server.source_authority.validate(getattr(self, "_source_access", None))
                    self.server.source_authority.require_admin(access)
                    result = action()
            else:
                result = action()
        except SourceAuthorityUnavailable as error:
            log.warning("native queue request refused: %s", type(error).__name__)
            self._error(503, str(error))
        except SourceAccessDenied as error:
            log.warning("native queue request denied (status %s)", error.status)
            self._error(error.status, str(error))
        except PermissionError as error:
            if self.server.source_authority is not None:
                log.warning("native queue request refused: %s", type(error).__name__)
            self._error(403, str(error) or "forbidden")
        except LookupError as error:
            if isinstance(error, IndexError | KeyError):  # a bug, not a missing resource: keep the traceback
                log.error("request %s %s raised %r:\n%s", self.command, self.path, error, traceback.format_exc())
            self._error(404, str(error) or "not found")
        except ValueError as error:
            self._error(400, str(error) or "bad request")
        except Exception as error:  # noqa: BLE001 - the service must answer every request
            code = getattr(error, "code", None)
            if isinstance(code, str):
                self._json(error_status(code), {"error": code, "detail": str(error)})
                return
            log.error("request %s %s failed:\n%s", self.command, self.path, traceback.format_exc())
            self._error(500, "internal error")
        else:
            if result is None:
                self._send(204, b"")
            else:
                self._json(200, _jsonable(result), extra=headers)

    def _authenticated(self) -> tuple[str, int] | None:
        self._source_access = None
        try:
            identity = self.server.auth.resolve(self.headers.get("Authorization"))
        except SourceAuthorityUnavailable as error:
            log.warning("native source authentication refused: %s", type(error).__name__)
            self._error(503, str(error))
            return None
        except SourceAccessDenied as error:
            log.warning("native source authentication denied (status %s)", error.status)
            self._error(error.status, str(error))
            return None
        if self.server.source_authority is not None and identity is not None:
            self._source_access = identity
            actor = identity.access.actor
            return principal_key(actor), int(actor.principal.native_id)
        if identity is None:
            source = "native source" if self.server.source_authority is not None else "GitHub"
            self._error(401, f"a {source} token in `Authorization: Bearer` is required")
        return identity

    def _authenticated_json(self):
        if self.server.source_authority is not None:
            token = NativeBearerAuth.token(self.headers.get("Authorization"))
            if token is None:
                self.close_connection = True
                return self._authenticated(), None  # Syntactic check only, before any body or source I/O.
            try:
                self.server.source_authority.require_control_credential(token)
            except SourceAccessDenied as error:
                self.close_connection = True
                self._error(error.status, str(error))
                return None, None
            # A slow request body must not keep an earlier native ACL grant.
            body = self._read_json()
            if body is not None and urllib.parse.urlsplit(self.path).path == "/tasks/claim":
                try:
                    binding = TaskBinding.parse(body.get("task_binding"))
                    ledger = self.server.controller.candidate_ci.ledger
                    if body.get("schema") != TASK_SCHEMA or binding != TaskBinding.from_policy(
                        ledger.policy, queue_epoch=ledger.epoch
                    ):
                        raise ValueError("native task policy mismatch")
                except (TypeError, ValueError):
                    self._error(400, "a matching qualified native task contract is required")
                    return None, None
                self._expected_task_binding = binding
            return (self._authenticated(), body) if body is not None else (None, None)
        identity = self._authenticated()
        return (identity, self._read_json()) if identity is not None else (None, None)

    def _source_task_kwargs(self, *, refresh=False):
        if self.server.source_authority is None:
            return {}
        result = {"source_access": self._source_access}
        if refresh:
            authority = self.server.source_authority
            token = self.headers["Authorization"][len("Bearer ") :].strip()
            result["source_refresh"] = lambda: authority.authenticate(token)
        return result

    # -- routes

    def do_HEAD(self) -> None:  # noqa: N802 - stdlib naming
        self.do_GET()

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        url = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(url.query)
        path = url.path
        if path == "/" or REPOSITORY_ROOT.match(path):
            self._send(200, RETIRED_PAGE, "text/html; charset=utf-8", {"Cache-Control": "public, max-age=300"})
        elif match := BATCH_PAGE.match(path):
            self._send(302, b"", "text/plain", {"Location": RETIRED_BATCH_URL.format(id=int(match.group(1)))})
        elif path in ("/health", "/health/"):
            self._send(200, b"ok\n", "text/plain")
        elif path in ("/status", "/status/"):
            self._call(self._status)
        elif path == "/status/summary":
            self._call(self._status_summary)
        elif path == "/statistics":
            self._call(self._statistics)
        elif path == "/statistics/landings":
            self._call(lambda: self._landings(query))
        elif path == "/claims/forgejo-landers":
            self._forgejo_landers()
        elif path == "/healthz":
            self._call(self._healthz)
        elif path == "/settings":
            self._call(self._settings)
        elif path == "/api/observation":
            repo = next(iter(self.server.config.repositories.values()), None)
            if repo is None:
                self._send(404, b"")
                return
            self._feed_reply("active-batches", repo, query)
        elif match := REPOSITORY_ROUTE.match(path):
            repo = self.server.config.repositories.get(int(match.group(1)))
            if repo is None:
                self._send(404, b"")
                return
            self._feed_reply(match.group(2), repo, query)
        else:
            self._error(404, "no such route")

    def do_POST(self) -> None:  # noqa: N802 - stdlib naming
        path = urllib.parse.urlsplit(self.path).path
        if path == "/webhook/forgejo":
            self._native_webhook()
            return
        if self.server.source_authority is not None:
            refused = {
                "/webhook/github": (404, "GitHub webhooks are not a native source authority"),
                "/admin/import-bors": (400, "unqualified Bors imports are unavailable for a native source"),
                "/admin/reconcile-approvals": (503, "qualified native approval reconciliation is not available"),
                "/admin/revoke-identity": (400, "native caller authority is read fresh; revoke access at the source"),
            }.get(path)
            if refused is not None:
                self.close_connection = True
                self._error(*refused)
                return
        if path == "/webhook/github":
            self._webhook()
            return
        if path == "/tasks/claim":
            self._task_claim()
            return
        if match := TASK_ROUTE.match(path):
            self._task(match.group(1), match.group(2))
            return
        if path == "/admin/settings":
            self._admin_settings()
            return
        if path == "/admin/urgent":
            self._admin_urgent()
            return
        if path in ("/admin/emergency", "/admin/emergency-cancel"):
            self._admin_emergency(cancel=path.endswith("-cancel"))
            return
        if path == "/admin/primary":
            self._admin_primary()
            return
        if path == "/admin/retry-ci":
            self._admin_retry_ci()
            return
        if path == "/admin/rebuild-head":
            self._admin_rebuild_head()
            return
        if path == "/admin/evict-native":
            self._admin_evict_native()
            return
        if path == "/admin/import-bors":
            self._admin_import_bors()
            return
        if path == "/admin/seed-outputs":
            self._admin_seed_outputs()
            return
        if path == "/admin/reconcile-approvals":
            self._admin_reconcile_approvals()
            return
        if path == "/admin/revoke-identity":
            self._admin_revoke_identity()
            return
        if path == "/tasks/inference":
            self._task_inference()
            return
        if path == "/bump-push" and self.server.bump_push is not None:
            self._bump_push()
            return
        self._error(404, "no such route")

    def _bump_push(self) -> None:
        """`POST /bump-push`: one listed worker's bump repair (`bump_push.BumpPushService.submit`)."""
        identity, body = self._authenticated_json()
        if identity is None or body is None:
            return
        self._call(lambda: self.server.bump_push.submit(identity[0], body))

    def _counters(self) -> dict:
        adapter = self.server.config.adapter
        client = getattr(adapter, "client", None)
        receiver = self.server.native_receiver or self.server.receiver
        return {
            "github": client.stats() if client is not None and hasattr(client, "stats") else {},
            "identities": self.server.identity_status(),
            "webhooks": {
                "received": receiver.received if receiver else 0,
                "duplicates": receiver.duplicates if receiver else 0,
                "ignored": receiver.ignored if receiver else 0,
            },
        }

    def _status(self, *, wait: float | None = None) -> dict:
        """The status document: the entrypoint's provider (runtime envelope around the controller's
        status) when given, else the controller's status with the service facts added. `wait` bounds
        the wait for the controller lock (`Controller.status`) where the provider or controller takes it."""
        provider = self.server.status_provider
        if provider is not None:
            status = dict(provider(wait=wait) if wait is not None and _accepts_wait(provider) else provider())
        else:
            controller = self.server.controller
            status_of = getattr(controller, "status", None)
            if status_of is None:
                status = {}
            elif wait is not None and _accepts_wait(status_of):
                status = dict(status_of(wait=wait) or {})
            else:
                status = dict(status_of() or {})
            status.update({"revision": self.server.revision, "started_at": feeds._iso(self.server.started_at)})
        status.update(self._counters())
        return status

    def _status_summary(self) -> dict:
        status = self._status(wait=HEALTHZ_LOCK_WAIT_SECONDS)
        summary = {key: status[key] for key in STATUS_SUMMARY_KEYS if key in status}
        if isinstance(summary.get("head"), dict):
            # The head's task carries the same bulky diagnostics as `tasks`; keep its identity and stall.
            summary["head"] = {key: summary["head"][key] for key in ("id", "stall") if key in summary["head"]}
        return summary

    def _healthz(self) -> dict:
        # The liveness probe must answer within a second even while a tick holds the controller lock.
        status = self._status(wait=HEALTHZ_LOCK_WAIT_SECONDS)
        return {
            "ok": True,
            "schema": status.get("schema"),
            "service": status.get("service"),
            "revision": status.get("revision", (status.get("service") or {}).get("revision")),
        }

    def _settings(self) -> dict:
        controller = self.server.controller
        status = (controller.status() if hasattr(controller, "status") else None) or {}
        return {"settings": dict(status.get("settings") or {}), "source": "controller"}

    def _admin(self, login: str) -> bool:
        """The admin predicate the security audit uses: repository-admin permission for the caller.

        The answer is cached per login (and persisted with the bearer identities) with the bearer
        cache's lifetime and served stale while GitHub cannot answer; a login never checked before
        is refused (503) during such an outage. Sends the error response itself when refusing.
        """
        if self.server.source_authority is not None:
            try:
                access = self.server.source_authority.validate(getattr(self, "_source_access", None))
                self.server.source_authority.require_admin(access)
            except SourceAuthorityUnavailable as error:
                log.warning("native source admin authority unavailable")
                self._error(503, str(error))
                return False
            except SourceAccessDenied as error:
                log.warning("native source admin authority denied")
                self._error(403, str(error))
                return False
            return True
        if login == getattr(self.server.auth, "local_login", None):
            self._error(403, "the local repair worker's credential is for the worker endpoints only")
            return False
        repo = next(iter(self.server.config.repositories.values()), None)
        if not repo:
            self._error(403, f"{login} is not a repository admin")
            return False
        try:
            admin = bool(self.server.admins.get(login, login, repo))
        except GitHubUnavailable:
            self._error(503, f"GitHub could not confirm whether {login} is a repository admin")
            return False
        if not admin:
            self._error(403, f"{login} is not a repository admin")
        return admin

    def _statistics(self) -> dict:
        from .statistics import snapshot

        controller = self.server.controller
        if self.server.source_authority is not None or not hasattr(controller, "store"):
            raise ValueError("controller ledger statistics are unavailable")
        repository = getattr(controller, "repository", None)
        if repository not in self.server.config.repositories.values():
            raise ValueError("repository statistics are not public")

        def compute() -> dict:
            return snapshot(
                controller.store.path, repository, controller.canonical_branch, now=self.server.config.clock()
            )

        cache = getattr(self.server, "statistics_cache", None)
        return compute() if cache is None else cache.get("statistics", compute)

    def _landings(self, query: dict) -> dict:
        from .statistics import landings

        controller = self.server.controller
        if self.server.source_authority is not None or not hasattr(controller, "store"):
            raise ValueError("controller ledger statistics are unavailable")
        repository = getattr(controller, "repository", None)
        if repository not in self.server.config.repositories.values():
            raise ValueError("repository statistics are not public")
        raw = (query.get("days") or ["14"])[-1]
        if not raw.isdigit():
            raise ValueError("days must be an integer")
        return landings(controller.store.path, repository, days=int(raw), now=self.server.config.clock())

    def _forgejo_landers(self) -> None:
        """The GitHub accounts of the Forgejo authors the queue landed, as `tauceti_queue.claims_access`
        last wrote them next to the ledger, for TauCeti's `claims-access` workflow. Served as written:
        this process holds no Forgejo admin credential and does no attribution itself. 503 until the
        file exists and is well formed, which the workflow reads as "nothing from Forgejo this run"."""
        from .claims_access import OUTPUT_NAME, SCHEMA

        controller = self.server.controller
        if self.server.source_authority is not None or not hasattr(controller, "store"):
            self._error(404, "claim attribution is unavailable")
            return
        try:
            document = json.loads(pathlib.Path(controller.store.path).with_name(OUTPUT_NAME).read_text())
        except (OSError, ValueError):
            document = None
        if not isinstance(document, dict) or document.get("schema") != SCHEMA:
            self._error(503, "claim attribution is not available")
            return
        self._json(200, document)

    def _feed_reply(self, which: str, repo: str, query: dict) -> None:
        if self.server.source_authority is not None:
            self._error(503, "qualified native source feeds are not available")
            return
        source = feeds.feed_source(self.server.controller)
        # Only the native controller guarantees retained, frozen admissions.
        # The legacy JSON schema and imported FeedSource behavior stay intact.
        headers = {"Link": FEED_HELP_LINK}
        if which == "active-batches" and isinstance(source, feeds.ControllerFeedSource):
            headers["TauCeti-Admission"] = "frozen-accepted-head/v1"
        self._call(lambda: self._feed(which, repo, query, source=source), headers=headers)

    def _feed(self, which: str, repo: str, query: dict, *, source=None) -> dict:
        if source is None:
            source = feeds.feed_source(self.server.controller)

        def compute() -> dict:
            with feeds.read_snapshot(source) as snapshot:
                return self._feed_document(which, repo, query, source=snapshot)

        cache = getattr(self.server, "feed_cache", None)
        if cache is None or not isinstance(source, feeds.ControllerFeedSource):
            return compute()
        base, batch_id, promoted = self._feed_query(repo, query, source=source)
        return cache.get((which, repo, base, batch_id, promoted and which == "candidates"), compute)

    @staticmethod
    def _feed_query(repo: str, query: dict, *, source) -> tuple[str, int | None, bool]:
        """The request's base branch, `batch_id` and `promoted` flag, as the feeds read them."""
        base = (query.get("base") or [None])[0]
        if not base:
            canonical = getattr(source, "canonical_branch", None)
            base = canonical(repo) if callable(canonical) else "main"
        batch_id = None
        raw_batch = (query.get("batch_id") or [""])[0]
        if re.fullmatch(r"[1-9]\d*", raw_batch):
            batch_id = int(raw_batch)
        return base, batch_id, (query.get("promoted") or [""])[0] == "true"

    def _feed_document(self, which: str, repo: str, query: dict, *, source) -> dict:
        base, batch_id, promoted = self._feed_query(repo, query, source=source)
        if which == "active-batches":
            return feeds.observation_feed(source, repo, base, batch_id, now=self.server.config.clock())
        return feeds.candidates_feed(source, repo, base, batch_id, promoted=promoted)

    def _webhook(self) -> None:
        if self.server.source_authority is not None:
            self._error(404, "GitHub webhooks are not a native source authority")
            return
        body = self._read_body()
        if body is None:
            return
        if not webhook.verify_signature(
            self.server.config.webhook_secret, body, self.headers.get("X-Hub-Signature-256")
        ):
            self._error(401, "bad signature")
            return
        try:
            payload = json.loads(body)
        except ValueError:
            self._error(400, "payload is not JSON")
            return
        if not isinstance(payload, dict):
            self._error(400, "payload must be a JSON object")
            return
        delivery = webhook.Delivery(
            event=str(self.headers.get("X-GitHub-Event") or ""),
            delivery_id=str(self.headers.get("X-GitHub-Delivery") or ""),
            payload=payload,
        )
        try:
            disposition = self.server.receiver.handle(delivery)
        except Exception:  # noqa: BLE001 - failed deliveries need explicit redelivery or reconciliation
            log.error("webhook %s %s failed:\n%s", delivery.event, delivery.delivery_id, traceback.format_exc())
            self._error(500, "delivery failed")
            return
        self._json(202, {"result": disposition})

    def _native_webhook(self):
        receiver = self.server.native_receiver
        if receiver is None:
            self._error(404, "native source notifications are unavailable")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._error(400, "invalid native notification length")
            self.close_connection = True
            return
        if not 0 <= length <= 1024 * 1024:
            self._error(413, "native notification exceeds one MiB")
            self.close_connection = True
            return
        body = self._read_body()
        if body is None:
            return
        try:
            result = receiver.handle(
                body,
                event=self.headers.get("X-Forgejo-Event", ""),
                delivery=self.headers.get("X-Forgejo-Delivery", ""),
                signature=self.headers.get("X-Forgejo-Signature", ""),
            )
        except PermissionError as error:
            self._error(401, str(error))
        except ValueError as error:
            self._error(400, str(error))
        except Exception:
            log.exception("native source invalidation failed")
            self._error(503, "source invalidation was not recorded; redeliver")
        else:
            self._json(202, {"result": result})

    def _worker_identity(self, body: dict) -> str:
        return str(body.get("worker") or self.headers.get("X-TauCeti-Worker") or "")

    def _task_claim(self) -> None:
        identity, body = self._authenticated_json()
        if identity is None or body is None:
            return
        login = identity[0]
        kwargs = self._source_task_kwargs()
        if self.server.source_authority is not None:
            kwargs["expected_binding"] = self._expected_task_binding
        elif "task_schemas" in body:
            schemas = body["task_schemas"]
            if (
                not isinstance(schemas, list)
                or len(schemas) > 8
                or any(not isinstance(schema, str) for schema in schemas)
            ):
                self._error(400, "task_schemas must be a bounded list of schema names")
                return
            from .mixed_tasks import SCHEMA

            if SCHEMA in schemas:
                kwargs["mixed_capable"] = True
        revision = body.get("revision")
        if isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{7,64}", revision):
            # The code the worker runs: a stalled repair is offered at once to a revision that has not tried it.
            kwargs["worker_revision"] = revision
        self._call(lambda: self.server.controller.claim_task(self._worker_identity(body), login, **kwargs))

    def _task(self, task_id: str, action: str) -> None:
        """`renew`, `result` and `release` carry the claim token the claim handed out; the
        controller's task API (`renew_task(task_id, claim_token)`, `submit_task(task_id, claim_token,
        tip_sha, worker_notes)`, `release_task(task_id, claim_token, reason, error)`) checks it."""
        identity, body = self._authenticated_json()
        if identity is None or body is None:
            return
        token = str(body.get("claim_token") or "")
        if not token:
            self._error(400, "`claim_token` is required")
            return
        tid = int(task_id) if task_id.isdigit() else task_id
        controller = self.server.controller
        if action == "renew":
            self._call(
                lambda: _renewal(
                    tid,
                    controller.renew_task(tid, token, **self._source_task_kwargs(refresh=True)),
                    getattr(controller, "lean_budget", None),
                )
            )
        elif action == "release":
            self._call(
                lambda: controller.release_task(
                    tid,
                    token,
                    str(body.get("reason") or "released"),
                    str(body.get("error") or ""),
                    # A clean preparation's attestation (decision 200), passed only when sent.
                    **({"notes": body["notes"]} if isinstance(body.get("notes"), dict) else {}),
                    **self._source_task_kwargs(),
                )
            )
        else:
            tip = str(body.get("tip_sha") or "")
            if not re.fullmatch(r"[0-9a-f]{40}", tip):
                self._error(400, "`tip_sha` must be a full commit SHA")
                return
            self._call(
                lambda: controller.submit_task(
                    tid,
                    token,
                    tip,
                    str(body.get("worker_notes") or ""),
                    **({"checkpoint": True} if action == "checkpoint" else {}),
                    **self._source_task_kwargs(refresh=True),
                )
            )

    def _admin_rebuild_head(self) -> None:
        identity, body = self._authenticated_json()
        if identity is None or body is None:
            return
        if not self._admin(identity[0]):
            return
        repo = str(body.get("repo") or next(iter(self.server.config.repositories.values()), ""))
        if self.server.source_authority is not None and repo != self.server.source_authority.source.repository.name:
            self._error(400, "`repo` must be the configured native source")
            return
        self._call(
            lambda: self.server.controller.rebuild_head(repo, identity[0], **self._source_task_kwargs(refresh=True))
        )

    def _admin_evict_native(self) -> None:
        identity, body = self._authenticated_json()
        if identity is None or body is None or not self._admin(identity[0]):
            return
        if self.server.source_authority is not None:
            self._error(400, "native-member eviction is for the GitHub-primary controller")
            return
        withdraw = body.get("withdraw", [])
        if (
            set(body) - {"repo", "withdraw"}
            or not isinstance(withdraw, list)
            or not all(isinstance(number, int) and not isinstance(number, bool) and number > 0 for number in withdraw)
        ):
            self._error(400, 'body must be {"withdraw": [GitHub PR numbers]} (optional `repo`)')
            return
        repo = str(body.get("repo") or next(iter(self.server.config.repositories.values()), ""))
        self._call(lambda: self.server.controller.evict_native(repo, identity[0], withdraw=withdraw))

    def _admin_primary(self) -> None:
        identity, body = self._authenticated_json()
        if identity is None or body is None or not self._admin(identity[0]):
            return
        if (
            set(body) != {"primary"}
            or not isinstance(body["primary"], str)
            or body["primary"] not in {"github", "forgejo"}
        ):
            self._error(400, "body must contain primary: github or forgejo")
            return
        self._call(lambda: self.server.controller.change_primary(body["primary"], identity[0]))

    def _admin_retry_ci(self) -> None:
        identity, body = self._authenticated_json()
        if identity is None or body is None:
            return
        if not self._admin(identity[0]):
            return
        repo = str(body.get("repo") or next(iter(self.server.config.repositories.values()), ""))
        if self.server.source_authority is not None and repo != self.server.source_authority.source.repository.name:
            self._error(400, "`repo` must be the configured native source")
            return
        request_id = body.get("request_id")
        if request_id is not None:
            if not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", request_id):
                self._error(400, "`request_id` must be the exact 32-character request nonce")
                return
            self._call(
                lambda: self.server.controller.retry_ci(
                    repo, identity[0], request_id=request_id, **self._source_task_kwargs(refresh=True)
                )
            )
        else:
            self._call(
                lambda: self.server.controller.retry_ci(repo, identity[0], **self._source_task_kwargs(refresh=True))
            )

    def _task_inference(self) -> None:
        """A worker reports whether an inference call succeeded (`report_inference`), for the hold."""
        identity, body = self._authenticated_json()
        if identity is None or body is None:
            return
        ok = body.get("ok")
        if not isinstance(ok, bool):
            self._error(400, "`ok` must be a boolean")
            return
        self._call(
            lambda: self.server.controller.report_inference(
                self._worker_identity(body), ok, str(body.get("error") or "")
            )
        )

    def _admin_settings(self) -> None:
        identity, body = self._authenticated_json()
        if identity is None or body is None:
            return
        if not self._admin(identity[0]):
            return
        self._call(lambda: self._apply_settings(identity[0], body))

    def _apply_settings(self, login: str, body: dict) -> dict:
        """`POST /admin/settings` with a JSON object `{"<key>": <value>, ...}`: every key of the
        controller's settings (`DEFAULT_SETTINGS`) may be set, each value of the type of its initial
        value. Unknown keys are refused before any value is applied."""
        controller = self.server.controller
        if hasattr(controller, "set_setting"):
            if hasattr(controller, "effective_settings"):
                known = controller.effective_settings()
                unknown = sorted(key for key in body if key not in known)
                if unknown:
                    raise ValueError(f"unknown setting {', '.join(unknown)}; known: {', '.join(sorted(known))}")
            for key, value in body.items():
                controller.set_setting(key, value, login)
            status = controller.status() if hasattr(controller, "status") else {}
            return {"settings": dict((status or {}).get("settings") or {}), "actor": login}
        return controller.update_settings(login, body)

    def _admin_urgent(self) -> None:
        identity, body = self._authenticated_json()
        if identity is None or body is None:
            return
        repo = str(body.get("repo") or next(iter(self.server.config.repositories.values()), ""))
        pr = body.get("pr")
        if repo not in self.server.config.repositories.values() or not isinstance(pr, int) or pr <= 0:
            self._error(400, "`repo` must be a served repository and `pr` a positive integer")
            return
        if not self._admin(identity[0]):
            return
        self._call(lambda: self.server.controller.mark_urgent(repo, pr, identity[0]))

    def _admin_emergency(self, *, cancel: bool) -> None:
        """`POST /admin/emergency {repo, pr, reason}` and `/admin/emergency-cancel {repo, pr}`. `repo` is
        passed to the controller, whose source checks accept a qualified native key too."""
        identity, body = self._authenticated_json()
        if identity is None or body is None:
            return
        repo = str(body.get("repo") or next(iter(self.server.config.repositories.values()), ""))
        pr = body.get("pr")
        reason = body.get("reason", "")
        if not repo or not isinstance(pr, int) or isinstance(pr, bool) or pr <= 0 or not isinstance(reason, str):
            self._error(400, "`repo` must name a repository, `pr` be a positive integer and `reason` text")
            return
        if not self._admin(identity[0]):
            return
        controller = self.server.controller
        if cancel:
            self._call(lambda: controller.cancel_emergency(repo, pr, identity[0], surface="endpoint"))
        else:
            self._call(lambda: controller.request_emergency(repo, pr, identity[0], surface="endpoint", reason=reason))

    def _admin_seed_outputs(self) -> None:
        """`POST /admin/seed-outputs`: an admin's verified build published under `revision`, listed for batch
        `batch_id` (`tauceti-queue seed-outputs`, `Controller.record_seeded_outputs`). The seed is recorded
        under the authenticated login."""
        identity, body = self._authenticated_json()
        if identity is None or body is None:
            return
        batch_id = body.get("batch_id")
        revision = body.get("revision")
        artifacts = body.get("artifacts", 0)
        if (
            not isinstance(batch_id, int)
            or isinstance(batch_id, bool)
            or batch_id <= 0
            or not isinstance(revision, str)
            or not isinstance(artifacts, int)
            or isinstance(artifacts, bool)
            or not isinstance(body.get("toolchain", ""), str)
            or not isinstance(body.get("note", ""), str)
        ):
            self._error(400, "`batch_id` must be a positive integer, `revision` a SHA, `artifacts` an integer")
            return
        if not self._admin(identity[0]):
            return
        self._call(
            lambda: self.server.controller.record_seeded_outputs(
                batch_id,
                revision,
                identity[0],
                toolchain=body.get("toolchain", ""),
                artifacts=artifacts,
                note=body.get("note", ""),
            )
        )

    def _admin_import_bors(self) -> None:
        """Bors's state at the cutover: `{"observation": feed, "candidates": journal | [journals], "dry_run", "release_head"}`."""
        identity, body = self._authenticated_json()
        if identity is None or body is None:
            return
        if self.server.source_authority is not None:
            self._error(400, "unqualified Bors imports are unavailable for a native source")
            return
        observation = body.get("observation")
        if not isinstance(observation, dict):
            self._error(400, "`observation` must be the observation feed document")
            return
        candidates = body.get("candidates")
        if candidates is not None and not isinstance(candidates, dict | list):
            self._error(400, "`candidates` must be a candidate journal document or a list of them")
            return
        if not self._admin(identity[0]):
            return
        self._call(
            lambda: self.server.controller.import_bors_state(
                observation,
                candidates,
                dry_run=bool(body.get("dry_run")),
                release_head=bool(body.get("release_head")),
            )
        )

    def _admin_reconcile_approvals(self) -> None:
        """One approval reconciliation pass now (`tauceti-queue reconcile-approvals`)."""
        identity, body = self._authenticated_json()
        if identity is None or body is None:
            return
        if not self._admin(identity[0]):
            return
        if self.server.source_authority is not None:
            self._error(503, "qualified native approval reconciliation is not available")
            return
        poller = self.server.poller
        if poller is None:
            self._error(503, "the approval poller is not running in this service")
            return
        request = getattr(poller, "request_discovery", None)
        if callable(request):
            request()
            self._json(200, {"requested": True, **poller.state.summary()})
            return
        self._call(lambda: poller.run_once(reason=f"operator {identity[0]}"))

    def _admin_revoke_identity(self) -> None:
        """Forget what the service cached about a login (its bearer tokens and admin answers), so
        the next request with any of its tokens asks GitHub again and an outage cannot serve them."""
        identity, body = self._authenticated_json()
        if identity is None or body is None:
            return
        if self.server.source_authority is not None:
            self._error(400, "native caller authority is read fresh; revoke access at the source")
            return
        login = body.get("login")
        if not isinstance(login, str) or not login:
            self._error(400, "`login` must be a GitHub login")
            return
        if not self._admin(identity[0]):
            return

        def revoke() -> dict:
            tokens = self.server.auth.revoke_login(login)
            admin = [cache.invalidate(login) for cache in self.server.identity_caches()[1:]]
            log.warning("%s revoked the cached identity of %s (%d tokens)", identity[0], login, tokens)
            return {"login": login, "tokens_forgotten": tokens, "admin_answers_forgotten": sum(admin)}

        self._call(revoke)


def _renewal(task_id, result, lean_budget=None) -> dict:  # noqa: E302
    """The renewal response; with the controller's current Lean job budget settings when it has them
    (`Controller.lean_budget`), which the worker applies to the running task (`repair_lean_budget`)."""
    response = dict(result) if isinstance(result, dict) else {"task_id": task_id, "expires_at": result}
    if lean_budget is not None:
        try:
            response.setdefault("lean_budget", lean_budget())
        except Exception:  # a renewal never fails for this
            log.exception("lean budget settings unavailable for the renewal of task %s", task_id)
    return response


def server_config(config, *, adapter=None, app=None, controller=None) -> ServerConfig:
    """A `ServerConfig` from the service's `tauceti_queue.config.Config` (the entrypoint's form).

    The webhook secret comes from the loaded App when given, else from `credentials_dir`; the
    adapter is the one passed, else the controller's `github`; repository id 1 is the configured
    repository, as it is for Bors.
    """
    if isinstance(config, ServerConfig):
        return config
    adapter = adapter or getattr(controller, "github", None)
    if adapter is None:
        raise ValueError("create_server needs the GitHub adapter (`adapter=`) or a controller with `.github`")
    if app is not None:
        secret = app.webhook_secret
    else:
        secret = (pathlib.Path(config.credentials_dir).expanduser() / "github-webhook-secret").read_bytes().strip()
    return ServerConfig(
        webhook_secret=secret,
        repositories={1: config.repository},
        adapter=adapter,
        host=config.listen_host,
        port=config.listen_port,
        review_app_id=int(getattr(config, "review_app_id", webhook.REVIEW_APP_ID) or webhook.REVIEW_APP_ID),
        bump_push_logins=_bump_push_logins(getattr(config, "bump_push_logins", "")),
    )


def _bump_push_logins(text: str) -> frozenset:
    from .bump_push import parse_logins

    return parse_logins(text)


def create_server(
    controller, config, *, status: Callable[[], dict] | None = None, adapter=None, app=None, poller=None
) -> QueueHTTPServer:
    """A server ready for `serve_forever()`; `server_address` carries the bound port.

    `config` is a `ServerConfig` or the service `Config`; `status` is the entrypoint's status
    document provider (`Service.status_document`), used for `/status` and `/healthz` when given;
    `poller` is the `approval_poll.ApprovalPoller` behind `/admin/reconcile-approvals`.
    """
    resolved = server_config(config, adapter=adapter, app=app, controller=controller)
    server = QueueHTTPServer((resolved.host, resolved.port), Handler, controller, resolved, status)
    server.poller = poller
    return server


def serve_in_thread(server: QueueHTTPServer) -> threading.Thread:
    thread = threading.Thread(target=server.serve_forever, name="tauceti-queue-http", daemon=True)
    thread.start()
    return thread
