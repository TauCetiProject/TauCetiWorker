"""Host-side Unix-socket CONNECT proxy for Antigravity OAuth token refresh inside Bubble.

Bubble enforces domain allowlists via launch-time ``/32`` iptables rules without updating them on
DNS rotation. Google Cloud Code inference hosts sit on static Anycast VIPs, whereas
``oauth2.googleapis.com`` rotates ``/32`` IPs frequently. This module keeps inference direct while
tunneling only ``CONNECT oauth2.googleapis.com:443`` from a container-local loopback forwarder
over a bind-mounted Unix domain socket resolved fresh on the host.
"""

from __future__ import annotations

import os
import re
import select
import shutil
import socket
import socketserver
import sys
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path

ALLOWED_CONNECT_TARGETS = frozenset({("oauth2.googleapis.com", 443)})
AGY_OAUTH_NO_PROXY = (
    "daily-cloudcode-pa.googleapis.com,"
    "cloudcode-pa.googleapis.com,"
    "jetski-webchannel.googleapis.com,"
    "www.googleapis.com,"
    "localhost,127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"
)

_MAX_HEADER_BYTES = 8192
_HEADER_TIMEOUT_S = 10.0
_CONNECT_TIMEOUT_S = 15.0
_RELAY_IDLE_TIMEOUT_S = 60.0
_MAX_CONNS = 16

_CONNECT_LINE_RE = re.compile(r"^CONNECT\s+([A-Za-z0-9.-]+):(\d+)\s+HTTP/1\.[01]$")


def _parse_connect_target(header_bytes: bytes) -> tuple[str, int] | None:
    """Parse an HTTP/1.x ``CONNECT host:port`` request line into ``(lower_host, port)``."""
    line_bytes = header_bytes.split(b"\n", 1)[0].rstrip(b"\r")
    try:
        line = line_bytes.decode("ascii")
    except UnicodeDecodeError:
        return None
    m = _CONNECT_LINE_RE.match(line)
    if not m:
        return None
    host = m.group(1).lower()
    port = int(m.group(2))
    if not (1 <= port <= 65535):
        return None
    return host, port


def _relay(a: socket.socket, b: socket.socket, *, idle_timeout: float = _RELAY_IDLE_TIMEOUT_S) -> None:
    """Copy bytes bidirectionally between two connected sockets until EOF or idle timeout."""
    peer = {a: b, b: a}
    open_inputs = [a, b]
    try:
        while open_inputs:
            readable, _, _ = select.select(open_inputs, [], [], idle_timeout)
            if not readable:
                break
            for src in readable:
                dst = peer[src]
                try:
                    data = src.recv(65536)
                except OSError:
                    open_inputs.clear()
                    break
                if not data:
                    if src in open_inputs:
                        open_inputs.remove(src)
                    try:
                        dst.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                    continue
                try:
                    dst.sendall(data)
                except OSError:
                    open_inputs.clear()
                    break
    except OSError:
        pass


def _default_connector(host: str, port: int) -> socket.socket:
    return socket.create_connection((host, port), timeout=_CONNECT_TIMEOUT_S)


class _UnixProxyServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = _MAX_CONNS

    def __init__(self, sock_path: str, proxy: AgyOAuthProxy) -> None:
        self.proxy = proxy
        super().__init__(sock_path, _ConnectHandler, bind_and_activate=False)


class _ConnectHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        proxy: AgyOAuthProxy = self.server.proxy  # type: ignore[attr-defined]
        if not proxy._conn_sem.acquire(blocking=False):
            return
        try:
            proxy._handle_client(self.request)
        finally:
            proxy._conn_sem.release()


class AgyOAuthProxy:
    """Host-side Unix-socket HTTP CONNECT tunnel restricted to allowlisted OAuth endpoints."""

    def __init__(
        self,
        *,
        allowed_targets: frozenset[tuple[str, int]] = ALLOWED_CONNECT_TARGETS,
        connector: Callable[[str, int], socket.socket] | None = None,
        max_conns: int = _MAX_CONNS,
    ) -> None:
        self.allowed_targets = allowed_targets
        self._connector = connector or _default_connector
        self._conn_sem = threading.BoundedSemaphore(max_conns)
        self._lock = threading.Lock()
        self.allowed_count = 0
        self.rejected_count = 0
        self._stopped = False

        tmp_base = Path("/tmp") if Path("/tmp").is_dir() else None
        self.outer_dir = Path(tempfile.mkdtemp(prefix="tct-agy-p-", dir=tmp_base))
        os.chmod(self.outer_dir, 0o700)
        self.mount_dir = self.outer_dir / "d"
        self.mount_dir.mkdir(mode=0o755)
        os.chmod(self.mount_dir, 0o755)
        self.sock_path = self.mount_dir / "p.sock"

        self._server = _UnixProxyServer(str(self.sock_path), self)
        try:
            self._server.server_bind()
            os.chmod(self.sock_path, 0o666)
            self._server.server_activate()
        except Exception:
            self._server.server_close()
            shutil.rmtree(self.outer_dir, ignore_errors=True)
            raise

        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.25},
            name="agy-oauth-proxy",
            daemon=True,
        )
        self._thread.start()

    def _handle_client(self, client: socket.socket) -> None:
        client.settimeout(_HEADER_TIMEOUT_S)
        buf = b""
        sep = b"\r\n\r\n"
        while sep not in buf and len(buf) < _MAX_HEADER_BYTES:
            try:
                chunk = client.recv(4096)
            except OSError:
                return
            if not chunk:
                break
            buf += chunk
        sep_idx = buf.find(sep)
        if sep_idx == -1:
            with self._lock:
                self.rejected_count += 1
            try:
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            return

        header_bytes = buf[:sep_idx]
        trailing = buf[sep_idx + len(sep) :]
        target = _parse_connect_target(header_bytes)
        if target is None or target not in self.allowed_targets:
            with self._lock:
                self.rejected_count += 1
            try:
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            return

        host, port = target
        try:
            upstream = self._connector(host, port)
        except OSError:
            try:
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            return

        try:
            with self._lock:
                self.allowed_count += 1
            client.settimeout(None)
            upstream.settimeout(None)
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if trailing:
                upstream.sendall(trailing)
            _relay(client, upstream)
        finally:
            try:
                upstream.close()
            except OSError:
                pass

    def stop(self) -> None:
        """Stop the proxy thread, close its listener socket, and remove its temp directory."""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
        try:
            self._server.shutdown()
        except OSError:
            pass
        try:
            self._server.server_close()
        except OSError:
            pass
        if self._thread.is_alive():
            self._thread.join(timeout=2.0)
        shutil.rmtree(self.outer_dir, ignore_errors=True)

    def __enter__(self) -> AgyOAuthProxy:
        return self

    def __exit__(self, *_exc) -> None:
        self.stop()


def start_agy_oauth_proxy() -> AgyOAuthProxy | None:
    """Start a host Unix-socket OAuth proxy on Linux (returns None on non-Linux hosts)."""
    if not sys.platform.startswith("linux"):
        return None
    return AgyOAuthProxy()


def _write_url_atomic(url_file: Path, url: str) -> None:
    url_file.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{url_file.name}.", dir=url_file.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(url + "\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, url_file)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class _LoopbackServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = _MAX_CONNS


class _LoopbackHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        sem: threading.BoundedSemaphore = self.server.conn_sem  # type: ignore[attr-defined]
        unix_sock: str = self.server.unix_sock  # type: ignore[attr-defined]
        if not sem.acquire(blocking=False):
            return
        upstream: socket.socket | None = None
        try:
            upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            upstream.connect(unix_sock)
            _relay(self.request, upstream)
        except OSError:
            pass
        finally:
            if upstream is not None:
                try:
                    upstream.close()
                except OSError:
                    pass
            sem.release()


def run_loopback_forwarder(
    unix_sock: str,
    url_file: str,
    *,
    stop_event: threading.Event | None = None,
    max_conns: int = _MAX_CONNS,
) -> None:
    """Listen on 127.0.0.1:<ephemeral>, publish the proxy URL, and forward connections to unix_sock."""
    srv = _LoopbackServer(("127.0.0.1", 0), _LoopbackHandler)
    srv.conn_sem = threading.BoundedSemaphore(max_conns)  # type: ignore[attr-defined]
    srv.unix_sock = unix_sock  # type: ignore[attr-defined]
    try:
        port = srv.server_address[1]
        _write_url_atomic(Path(url_file), f"http://127.0.0.1:{port}")
        if stop_event is not None:

            def watch_stop() -> None:
                stop_event.wait()
                try:
                    srv.shutdown()
                except OSError:
                    pass

            threading.Thread(target=watch_stop, daemon=True).start()
        srv.serve_forever(poll_interval=0.2)
    finally:
        srv.server_close()


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) == 3 and args[0] == "forward":
        run_loopback_forwarder(args[1], args[2])
        return 0
    print("usage: agy_oauth_proxy.py forward <unix_sock> <url_file>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
