#!/usr/bin/env python3
"""Bounded, address-family tolerant connects (tauceti_worker.net_connect).

A dead first address is a local listener whose accept queue is full: Linux drops further SYNs, so
a connect to it sits in SYN-SENT, as one to a blackholed IPv6 route does.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import http.client
import http.server
import selectors
import socket
import sys
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import tauceti_worker  # noqa: F401  (importing the package installs the bounded connects)
from tauceti_worker import net_connect


def _info(port, family=socket.AF_INET, host="127.0.0.1"):
    return (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (host, port))


class _Blackhole:
    """A loopback port whose connects hang: its one-slot accept queue is already full."""

    def __enter__(self):
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(0)
        self.port = self.listener.getsockname()[1]
        self.fillers = []
        for _ in range(8):
            sock = socket.socket()
            sock.setblocking(False)
            sock.connect_ex(("127.0.0.1", self.port))
            self.fillers.append(sock)
            # The connect that does not complete is the one whose SYN the full queue dropped.
            with selectors.DefaultSelector() as selector:
                selector.register(sock, selectors.EVENT_WRITE)
                if not selector.select(0.2):
                    break
        else:
            raise unittest.SkipTest("this platform refuses, rather than drops, connects to a full queue")
        return self

    def __exit__(self, *exc):
        for sock in self.fillers:
            sock.close()
        self.listener.close()


class _Live:
    def __enter__(self):
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(16)
        self.port = self.listener.getsockname()[1]
        return self

    def __exit__(self, *exc):
        self.listener.close()


def _resolver(*infos):
    calls = []

    def getaddrinfo(host, port, *args, **kwargs):
        calls.append((host, port))
        return list(infos)

    getaddrinfo.calls = calls
    return patch.object(net_connect.socket, "getaddrinfo", getaddrinfo), calls


class Connects(unittest.TestCase):
    def test_a_blackholed_first_address_falls_through_to_the_next(self):
        with _Blackhole() as dead, _Live() as live:
            resolver, _ = _resolver(_info(dead.port), _info(live.port))
            with resolver:
                started = time.monotonic()
                sock = net_connect.create_connection(("forge.test", 443), 30, connect_timeout=5)
                elapsed = time.monotonic() - started
            with sock:
                self.assertEqual(sock.getpeername()[1], live.port)
                self.assertEqual(sock.gettimeout(), 30, "the read timeout is the caller's")
        # Staggered, not sequential: the live address is tried a quarter second after the dead one,
        # not after its whole connect timeout.
        self.assertLess(elapsed, 2)

    def test_a_refused_address_falls_through_at_once(self):
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
        closed.close()
        with _Live() as live:
            resolver, _ = _resolver(_info(port), _info(live.port))
            with resolver:
                sock = net_connect.create_connection(("forge.test", 443), 30, stagger=10)
            with sock:
                self.assertEqual(sock.getpeername()[1], live.port)

    def test_an_unanswered_connect_ends_after_the_connect_timeout(self):
        with _Blackhole() as dead:
            resolver, _ = _resolver(_info(dead.port))
            with resolver:
                started = time.monotonic()
                with self.assertRaises(OSError):
                    net_connect.create_connection(("forge.test", 443), 120, connect_timeout=0.5)
                self.assertLess(time.monotonic() - started, 2, "not the 120 s read timeout")

    def test_the_connect_timeout_never_exceeds_the_request_timeout(self):
        with _Blackhole() as dead:
            resolver, _ = _resolver(_info(dead.port))
            with resolver:
                started = time.monotonic()
                with self.assertRaises(OSError):
                    net_connect.create_connection(("forge.test", 443), 0.3)
                self.assertLess(time.monotonic() - started, 2)

    def test_every_address_failing_raises(self):
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
        closed.close()
        resolver, _ = _resolver(_info(port), _info(port))
        with resolver:
            with self.assertRaises(ConnectionRefusedError):
                net_connect.create_connection(("forge.test", 443), 5)
            with self.assertRaises(ExceptionGroup) as raised:
                net_connect.create_connection(("forge.test", 443), 5, all_errors=True)
        self.assertEqual(len(raised.exception.exceptions), 2)

    def test_families_alternate_starting_with_the_first(self):
        v6a, v6b = _info(1, socket.AF_INET6, "::1"), _info(2, socket.AF_INET6, "::2")
        v4a, v4b = _info(3), _info(4)
        self.assertEqual(net_connect._interleave([v6a, v6b, v4a, v4b]), [v6a, v4a, v6b, v4b])
        self.assertEqual(net_connect._interleave([v4a, v6a, v6b]), [v4a, v6a, v6b])


class Deadlines(unittest.TestCase):
    def test_no_connection_opens_after_the_deadline(self):
        resolver, calls = _resolver(_info(1))
        with resolver, net_connect.deadline(0):
            self.assertTrue(net_connect.expired())
            with self.assertRaises(TimeoutError):
                net_connect.create_connection(("forge.test", 443), 30)
        self.assertEqual(calls, [], "nothing is resolved or connected")
        self.assertIsNone(net_connect.remaining())

    def test_the_deadline_ends_a_pending_connect(self):
        with _Blackhole() as dead:
            resolver, _ = _resolver(_info(dead.port))
            with resolver, net_connect.deadline(0.5):
                started = time.monotonic()
                with self.assertRaises(TimeoutError):
                    net_connect.create_connection(("forge.test", 443), 30, connect_timeout=30)
                self.assertLess(time.monotonic() - started, 2)

    def test_an_open_socket_waits_no_longer_than_the_deadline(self):
        with _Live() as live:
            resolver, _ = _resolver(_info(live.port))
            with resolver, net_connect.deadline(5):
                with net_connect.create_connection(("forge.test", 443), 30) as sock:
                    self.assertLessEqual(sock.gettimeout(), 5)
                with net_connect.create_connection(("forge.test", 443), None) as sock:
                    self.assertLessEqual(sock.gettimeout(), 5, "even a blocking request")
            with resolver:
                with net_connect.create_connection(("forge.test", 443), None) as sock:
                    self.assertIsNone(sock.gettimeout(), "no deadline keeps a blocking request blocking")

    def test_a_hung_resolver_ends_at_the_deadline(self):
        release = threading.Event()

        def getaddrinfo(*args, **kwargs):
            release.wait(30)
            return [_info(1)]

        try:
            with patch.object(net_connect.socket, "getaddrinfo", getaddrinfo), net_connect.deadline(0.5):
                started = time.monotonic()
                with self.assertRaises(TimeoutError):
                    net_connect.create_connection(("forge.test", 443), 30)
                self.assertLess(time.monotonic() - started, 2)
        finally:
            release.set()

    def test_a_fixed_source_port_tries_addresses_one_at_a_time(self):
        with _Blackhole() as dead, _Live() as live:
            probe = socket.socket()
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
            probe.close()
            resolver, _ = _resolver(_info(dead.port), _info(live.port))
            with resolver:
                sock = net_connect.create_connection(("forge.test", 443), 30, ("127.0.0.1", port), connect_timeout=0.5)
            with sock:
                self.assertEqual(sock.getpeername()[1], live.port)
                self.assertEqual(sock.getsockname()[1], port)

    def test_a_shared_cache_lock_wait_ends_at_the_deadline(self):
        from tauceti_worker import github_transport as transport

        key, identity = ["net_connect", "deadline"], "net-connect-test"
        path = transport._shared_path(key, identity)
        with transport.locked(path.with_suffix(".lock"), timeout=1), net_connect.deadline(0.5):
            started = time.monotonic()
            value = transport.shared_read(key, lambda: "fetched", identity=identity, lock_timeout=300)
            self.assertLess(time.monotonic() - started, 2, "not the 300 s lock wait")
        self.assertEqual(value, "fetched")

    def test_nested_deadlines_keep_the_earlier(self):
        with net_connect.deadline(5):
            with net_connect.deadline(100):
                self.assertLessEqual(net_connect.remaining(), 5)


class HTTPRequests(unittest.TestCase):
    def test_tunnel_preserves_shorter_timeouts_and_closes_on_expiry(self):
        for left in (None, 5, 0, -1):
            with self.subTest(left=left):
                conn = http.client.HTTPSConnection("proxy.invalid")
                conn.set_tunnel("forgejo.invalid")
                client, proxy = socket.socketpair()
                with client, proxy, patch.object(net_connect, "remaining", return_value=left):
                    conn.sock = client
                    client.settimeout(1)
                    proxy.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                    if left is None or left > 0:
                        conn._tunnel()
                        self.assertEqual(client.gettimeout(), 1)
                    else:
                        with self.assertRaises(TimeoutError):
                            conn._tunnel()
                        self.assertIsNone(conn.sock)
                        self.assertEqual(client.fileno(), -1)

    def test_urllib_requests_fall_through_a_blackholed_address(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = b"ok"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with _Blackhole() as dead:
                resolver, calls = _resolver(_info(dead.port), _info(server.server_address[1]))
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with resolver:
                    started = time.monotonic()
                    with opener.open("http://forge.test/", timeout=30) as response:
                        self.assertEqual(response.read(), b"ok")
                    self.assertLess(time.monotonic() - started, 2)
                self.assertEqual(calls, [("forge.test", 80)], "http.client connected through net_connect")
        finally:
            server.shutdown()
            server.server_close()

    def test_a_trickling_response_ends_at_the_deadline(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "1000")
                self.end_headers()
                for _ in range(1000):  # a byte every 50 ms: each wait is short, the whole is not
                    try:
                        self.wfile.write(b"x")
                        self.wfile.flush()
                    except OSError:
                        return
                    time.sleep(0.05)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with net_connect.deadline(1):
                started = time.monotonic()
                with self.assertRaises(TimeoutError):
                    with opener.open(f"http://127.0.0.1:{server.server_address[1]}/", timeout=30) as response:
                        response.read()
                self.assertLess(time.monotonic() - started, 3)
            with opener.open(f"http://127.0.0.1:{server.server_address[1]}/", timeout=30) as response:
                self.assertIsInstance(response, http.client.HTTPResponse)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
