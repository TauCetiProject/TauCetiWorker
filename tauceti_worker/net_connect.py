"""Bounded, address-family tolerant TCP connects for every HTTP client in a worker process.

`http.client` (and so `urllib` and the Forgejo REST client) opens its sockets with
`socket.create_connection`, which tries each address getaddrinfo returns in turn and gives each
the whole request timeout. A host whose IPv6 route to the forge is dead (SYNs dropped, the
connect sits in SYN-SENT) then spends the full read timeout, 30 or 120 seconds, on every request
before it tries IPv4, and a worker holding a host-wide lock across many requests holds it for
tens of minutes (December 2026, tauchonki).

`install()` makes `http.client` connect as RFC 8305 ("happy eyeballs") describes: addresses
alternate between families, a new attempt starts every CONNECT_STAGGER_S while earlier ones are
still pending (or at once when one fails), the first to connect wins, and each attempt gets at
most CONNECT_TIMEOUT_S, whatever the read timeout. A dead first address then costs a quarter of
a second, not a timeout.

`deadline(seconds)` bounds every connection opened inside it: no lookup or connect starts after
the deadline, a lookup or connect ends by it, an opened socket's timeout is cut to the time left,
and reading a response fails once the deadline has passed.
A holder of a shared cross-worker lock wraps its network calls in one, so its requests fail
rather than hold the lock past the deadline.

Git and `gh` subprocesses do not come through here: libcurl (Git over HTTPS) and Go's dialer
(`gh`) already fall back between address families after a few hundred milliseconds.
"""

from __future__ import annotations

import contextlib
import contextvars
import errno
import functools
import http.client
import io
import math
import os
import selectors
import socket
import threading
import time

# Each address's connect attempt ends after this long, separately from the read timeout. The
# forge answers a connect in about 20 ms; this allows for a loaded host or network.
CONNECT_TIMEOUT_S = 10.0
# RFC 8305's recommended Connection Attempt Delay: the next address is tried this long after the
# previous attempt started, while it may still succeed.
CONNECT_STAGGER_S = 0.25
# Name resolution is given up after this long; the system resolver's own retries take 5-10 s.
RESOLVE_TIMEOUT_S = 20.0

_deadline = contextvars.ContextVar("tauceti_network_deadline", default=None)
_IN_PROGRESS = {errno.EINPROGRESS, errno.EALREADY, errno.EWOULDBLOCK, errno.EAGAIN}


def _now():
    return time.monotonic()


@contextlib.contextmanager
def deadline(seconds):
    """Bound every connection opened in this context (and contexts copied from it) to end within
    `seconds`. Nested deadlines keep the earlier one."""
    ends = _now() + seconds
    outer = _deadline.get()
    token = _deadline.set(ends if outer is None else min(outer, ends))
    try:
        yield
    finally:
        _deadline.reset(token)


def remaining():
    """Seconds left before the current deadline, or None outside any deadline."""
    ends = _deadline.get()
    return None if ends is None else ends - _now()


def expired():
    left = remaining()
    return left is not None and left <= 0


def _interleave(infos):
    """RFC 8305 section 4: keep getaddrinfo's (RFC 6724) order within each family, starting with
    the family of the first address, and alternate between families."""
    families = {}
    for info in infos:
        families.setdefault(info[0], []).append(info)
    queues = [list(rows) for rows in families.values()]
    ordered = []
    while any(queues):
        for rows in queues:
            if rows:
                ordered.append(rows.pop(0))
    return ordered


def _deadline_error():
    return TimeoutError("network deadline passed before the connection opened")


def _race(infos, *, per_address, stagger, source_address, ends):
    """Connect to the first of `infos` to answer; return (socket, errors).

    A socket stays in `pending` until it is closed or returned, so every exit closes the rest.
    """
    pending = {}
    errors = []
    queue = list(infos)
    next_start = 0.0
    winner = None
    selector = selectors.DefaultSelector()
    try:
        while winner is None and (queue or pending):
            now = _now()
            if ends is not None and now >= ends:
                errors.append(_deadline_error())
                break
            if queue and (not pending or now >= next_start):
                family, kind, proto, _, address = queue.pop(0)
                sock = None
                try:
                    sock = socket.socket(family, kind, proto)
                    sock.setblocking(False)
                    if source_address:
                        sock.bind(source_address)
                    code = sock.connect_ex(address)
                except OSError as error:
                    errors.append(error)
                    if sock is not None:
                        sock.close()
                    continue
                if code == 0:
                    winner = sock
                    break
                if code not in _IN_PROGRESS:
                    errors.append(OSError(code, os.strerror(code)))
                    sock.close()
                    continue
                expiry = now + per_address
                pending[sock] = expiry if ends is None else min(expiry, ends)
                selector.register(sock, selectors.EVENT_WRITE)
                next_start = now + stagger
                continue
            wake = min(pending.values())
            if queue:
                wake = min(wake, next_start)
            ready = selector.select(max(0.0, wake - now))
            if ends is not None and _now() >= ends:
                continue  # the loop's deadline check ends the race; a late answer does not win
            for key, _ in ready:
                sock = key.fileobj
                selector.unregister(sock)
                try:
                    code = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                except OSError as error:
                    code = error.errno or errno.EIO
                if code == 0 and winner is None:
                    del pending[sock]
                    winner = sock
                    continue
                if code:
                    errors.append(OSError(code, os.strerror(code)))
                del pending[sock]
                sock.close()
            now = _now()
            for sock, expiry in list(pending.items()):
                if now >= expiry:
                    selector.unregister(sock)
                    del pending[sock]
                    sock.close()
                    errors.append(TimeoutError("timed out"))
    finally:
        for sock in pending:
            sock.close()
        selector.close()
    return winner, errors


def _resolve(host, port, limit):
    """getaddrinfo, given up after `limit` seconds. A hung resolver (an NSS backend, say) would
    otherwise hold its caller, and any lock it holds, without bound; the abandoned lookup finishes
    on its daemon thread."""
    outcome = {}
    done = threading.Event()

    def lookup():
        try:
            outcome["infos"] = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        except BaseException as error:  # handed to the caller
            outcome["error"] = error
        finally:
            done.set()

    threading.Thread(target=lookup, name="tauceti-resolve", daemon=True).start()
    if not done.wait(max(0.0, limit)):
        raise TimeoutError(f"name resolution for {host} timed out")
    if "error" in outcome:
        raise outcome["error"]
    return outcome["infos"]


def create_connection(
    address,
    timeout=socket._GLOBAL_DEFAULT_TIMEOUT,
    source_address=None,
    *,
    all_errors=False,
    connect_timeout=None,
    stagger=None,
):
    """`socket.create_connection` with bounded name resolution and bounded, staggered
    per-address connects (see the module).

    `timeout` stays the returned socket's timeout, cut to the time left before any `deadline`.
    """
    numeric = timeout is not None and timeout is not socket._GLOBAL_DEFAULT_TIMEOUT
    if numeric and timeout <= 0:
        # A non-blocking connect request keeps the standard library's behaviour.
        return socket.create_connection(address, timeout, source_address, all_errors=all_errors)
    per_address = CONNECT_TIMEOUT_S if connect_timeout is None else connect_timeout
    if numeric:
        per_address = min(per_address, timeout)
    ends = _deadline.get()
    if ends is not None and _now() >= ends:
        raise _deadline_error()
    host, port = address
    infos = _resolve(host, port, RESOLVE_TIMEOUT_S if ends is None else min(RESOLVE_TIMEOUT_S, ends - _now()))
    if not infos:
        raise OSError("getaddrinfo returns an empty list")
    if stagger is None:
        stagger = CONNECT_STAGGER_S
    if source_address and source_address[1]:
        # Every attempt would bind the same local port, so attempts cannot overlap.
        stagger = math.inf
    sock, errors = _race(
        _interleave(infos), per_address=per_address, stagger=stagger, source_address=source_address, ends=ends
    )
    if sock is None:
        if ends is not None and _now() >= ends:
            raise _deadline_error()
        if all_errors:
            raise ExceptionGroup("create_connection failed", errors)
        raise errors[0]
    try:
        final = socket.getdefaulttimeout() if timeout is socket._GLOBAL_DEFAULT_TIMEOUT else timeout
        if ends is not None:
            left = ends - _now()
            if left <= 0:
                raise _deadline_error()
            final = left if final is None else min(final, left)
        sock.settimeout(final)
    except BaseException:
        sock.close()
        raise
    return sock


class _DeadlineReader(socket.SocketIO):
    """A response's socket reader that cuts each wait to the time left before `ends` and fails
    once it has passed, so a server that keeps sending slowly cannot carry a response past it."""

    def __init__(self, sock, ends):
        super().__init__(sock, "rb")
        self._ends = ends
        self._base = sock.gettimeout()

    def readinto(self, b):
        left = self._ends - _now()
        if left <= 0:
            self._timeout_occurred = True
            raise TimeoutError("network deadline passed while reading a response")
        self._sock.settimeout(left if self._base is None else min(self._base, left))
        return super().readinto(b)


class _DeadlineSocket:
    """What `http.client.HTTPResponse` reads from: only `makefile` is used."""

    def __init__(self, sock, ends):
        self._sock, self._ends = sock, ends

    def makefile(self, mode="rb", *args, **kwargs):
        if mode != "rb":
            return self._sock.makefile(mode, *args, **kwargs)
        # As socket.makefile does, so the connection's socket may close while the response is
        # still read (urllib closes it as soon as it has the response).
        self._sock._io_refs += 1
        return io.BufferedReader(_DeadlineReader(self._sock, self._ends))


class _DeadlineResponse(http.client.HTTPResponse):
    def __init__(self, sock, *args, **kwargs):
        ends = _deadline.get()
        if ends is not None and isinstance(sock, socket.socket):
            sock = _DeadlineSocket(sock, ends)
        super().__init__(sock, *args, **kwargs)


def install():
    """Make every `http.client` connection in this process connect through `create_connection`,
    and read its responses within any `deadline`.

    http.client binds `socket.create_connection` to each connection as it is constructed, so this
    replaces that binding rather than the socket module's function, leaving other callers alone.
    """
    cls = http.client.HTTPConnection
    if getattr(cls.__init__, "_tauceti_bounded_connect", False):
        return
    original = cls.__init__

    def __init__(self, *args, **kwargs):
        original(self, *args, **kwargs)
        self._create_connection = create_connection

    __init__._tauceti_bounded_connect = True
    __init__.__wrapped__ = original
    __init__.__doc__ = original.__doc__
    cls.__init__ = __init__
    original_tunnel = cls._tunnel

    @functools.wraps(original_tunnel)
    def _tunnel(self):
        original_tunnel(self)
        # CONNECT can spend most of the timeout set before reading the proxy's
        # reply. HTTPSConnection now wraps this socket and starts TLS immediately.
        left = remaining()
        if left is None:
            return
        try:
            if left <= 0:
                raise _deadline_error()
            timeout = self.sock.gettimeout()
            self.sock.settimeout(left if timeout is None else min(timeout, left))
        except BaseException:
            self.close()
            raise

    cls._tunnel = _tunnel
    if cls.response_class is http.client.HTTPResponse:
        cls.response_class = _DeadlineResponse
