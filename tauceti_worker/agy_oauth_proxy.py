"""Host-side OAuth proxy for Antigravity token refresh and userinfo inside Bubble.

Bubble enforces domain allowlists via launch-time ``/32`` iptables rules without updating them on
DNS rotation. Google Cloud Code inference hosts sit on static Anycast VIPs, whereas
``oauth2.googleapis.com`` and ``www.googleapis.com`` are kept out of ``--allow-domain`` entirely.
On Linux, a host Unix-socket proxy terminates ephemeral TLS for those two endpoints and substitutes
the host-RAM ``refresh_token``. On non-Linux (macOS/Colima where virtio-fs cannot pass Unix sockets),
a host file-mailbox daemon pairs with an in-container ephemeral TLS bridge over ``inbox:rw`` /
``outbox:ro`` mounts with the same zero-refresh-token guarantee.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import selectors
import shlex
import shutil
import socket
import socketserver
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

ALLOWED_CONNECT_TARGETS = frozenset({("oauth2.googleapis.com", 443)})
_TLS_OAUTH_TARGETS = frozenset({("oauth2.googleapis.com", 443), ("www.googleapis.com", 443)})
_ALLOWED_TOKEN_PARAMS = frozenset({"grant_type", "refresh_token", "client_id", "client_secret"})
AGY_OAUTH_NO_PROXY = (
    "daily-cloudcode-pa.googleapis.com,"
    "cloudcode-pa.googleapis.com,"
    "jetski-webchannel.googleapis.com,"
    "localhost,127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"
)

_MAX_HEADER_BYTES = 8192
_MAX_BODY_BYTES = 16384
_HEADER_TIMEOUT_S = 10.0
_CONNECT_TIMEOUT_S = 15.0
_RELAY_IDLE_TIMEOUT_S = 60.0
_TOKEN_CACHE_SKEW_S = 600.0
_MAX_CONNS = 16
_STUB_META_KEYS = ("auth_method", "id_token_email", "writer_id")

_MAILBOX_REQ_RE = re.compile(r"^[0-9a-f]{32}\.request$")
_MAILBOX_POLL_S = 0.05
_MAILBOX_CLIENT_POLL_S = 0.025
_MAILBOX_RPC_TIMEOUT_S = 20.0
_MAILBOX_REPLY_TTL_S = 15.0
_MAILBOX_MAX_INFLIGHT = 16

_CONNECT_LINE_RE = re.compile(r"^CONNECT ([A-Za-z0-9.-]+):(\d+) HTTP/1\.[01]$")
_HTTP_REQ_RE = re.compile(r"^([A-Z]+)\s+(\S+)\s+HTTP/1\.[01]$")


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
    try:
        with selectors.DefaultSelector() as sel:
            sel.register(a, selectors.EVENT_READ)
            sel.register(b, selectors.EVENT_READ)
            while sel.get_map():
                events = sel.select(timeout=idle_timeout)
                if not events:
                    break
                for key, _ in events:
                    src = key.fileobj
                    assert isinstance(src, socket.socket)
                    dst = peer[src]
                    try:
                        data = src.recv(65536)
                    except OSError:
                        return
                    if not data:
                        try:
                            sel.unregister(src)
                        except (KeyError, ValueError):
                            pass
                        try:
                            dst.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                        continue
                    try:
                        dst.sendall(data)
                    except OSError:
                        return
    except (OSError, ValueError):
        pass


def _default_connector(host: str, port: int) -> socket.socket:
    return socket.create_connection((host, port), timeout=_CONNECT_TIMEOUT_S)


def _parse_expiry_ts(raw: object) -> float | None:
    """Parse an RFC3339 timestamp (with optional sub-microsecond digits) into a UTC POSIX timestamp."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    normalized = re.sub(r"(\.\d{6})\d+", r"\1", raw.strip())
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _mint_ephemeral_oauth_tls(work_dir: Path, ca_out: Path, *, ca_mode: int = 0o644) -> ssl.SSLContext:
    """Mint an ephemeral EC P-256 CA + ``oauth2.googleapis.com`` leaf cert, deleting all keys."""
    with tempfile.TemporaryDirectory(prefix="cert-", dir=work_dir) as td:
        td_path = Path(td)
        ca_key = td_path / "ca.key"
        ca_crt = td_path / "ca.crt"
        srv_key = td_path / "srv.key"
        srv_csr = td_path / "srv.csr"
        srv_crt = td_path / "srv.crt"
        srv_ext = td_path / "srv.ext"

        srv_ext.write_text(
            "basicConstraints=CA:FALSE\n"
            "subjectAltName=DNS:oauth2.googleapis.com,DNS:www.googleapis.com\n"
            "keyUsage=critical,digitalSignature,keyEncipherment\n"
            "extendedKeyUsage=serverAuth\n"
            "subjectKeyIdentifier=hash\n"
            "authorityKeyIdentifier=keyid,issuer\n",
            encoding="utf-8",
        )
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:prime256v1",
                "-nodes",
                "-keyout",
                str(ca_key),
                "-out",
                str(ca_crt),
                "-days",
                "2",
                "-subj",
                "/CN=TauCeti Ephemeral OAuth CA",
                "-addext",
                "basicConstraints=critical,CA:TRUE,pathlen:0",
                "-addext",
                "keyUsage=critical,keyCertSign",
                "-addext",
                "subjectKeyIdentifier=hash",
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "openssl",
                "req",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:prime256v1",
                "-nodes",
                "-keyout",
                str(srv_key),
                "-out",
                str(srv_csr),
                "-subj",
                "/CN=oauth2.googleapis.com",
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "openssl",
                "x509",
                "-req",
                "-in",
                str(srv_csr),
                "-CA",
                str(ca_crt),
                "-CAkey",
                str(ca_key),
                "-CAcreateserial",
                "-out",
                str(srv_crt),
                "-days",
                "2",
                "-extfile",
                str(srv_ext),
            ],
            check=True,
            capture_output=True,
        )
        fd, tmp_ca = tempfile.mkstemp(prefix=f".{ca_out.name}.", dir=ca_out.parent)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(ca_crt.read_bytes())
            os.chmod(tmp_ca, ca_mode)
            os.replace(tmp_ca, ca_out)
        except Exception:
            try:
                os.unlink(tmp_ca)
            except OSError:
                pass
            raise
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(str(srv_crt), str(srv_key))
        return ctx


def _default_token_exchanger(body: bytes, headers: dict[str, str]) -> tuple[int, bytes]:
    req = urllib.request.Request(
        "https://oauth2.googleapis.com/token",
        data=body,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=_CONNECT_TIMEOUT_S) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as e:
        return int(e.code), e.read()


def _default_userinfo_fetcher(headers: dict[str, str]) -> tuple[int, bytes]:
    req = urllib.request.Request(
        "https://www.googleapis.com/oauth2/v2/userinfo",
        headers=headers,
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=_CONNECT_TIMEOUT_S) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as e:
        return int(e.code), e.read()


def _send_http_json(sock: socket.socket, status: int, reason: str, payload: object) -> None:
    body = json.dumps(payload).encode("utf-8")
    head = (
        f"HTTP/1.1 {status} {reason}\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Cache-Control: no-store\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")
    try:
        sock.sendall(head + body)
    except OSError:
        pass


def _read_connect_header(client: socket.socket) -> tuple[bytes, bytes] | None:
    """Read an HTTP CONNECT request header block from ``client``, returning ``(headers, trailing)``."""
    client.settimeout(_HEADER_TIMEOUT_S)
    buf = b""
    sep = b"\r\n\r\n"
    while sep not in buf and len(buf) < _MAX_HEADER_BYTES:
        try:
            chunk = client.recv(4096)
        except OSError:
            return None
        if not chunk:
            break
        buf += chunk
    sep_idx = buf.find(sep)
    if sep_idx == -1:
        return None
    return buf[:sep_idx], buf[sep_idx + len(sep) :]


def _handle_tls_http_request(
    tls_sock: socket.socket,
    target: tuple[str, int],
    *,
    token_handler: Callable[[dict[str, list[str]], dict[str, str]], tuple[int, str, dict[str, object]]],
    userinfo_handler: Callable[[dict[str, str]], tuple[int, str, dict[str, object]]],
) -> None:
    """Handle one HTTP/1.x request inside an OAuth TLS tunnel and send its JSON response."""
    try:
        tls_sock.settimeout(_HEADER_TIMEOUT_S)
        buf = b""
        sep = b"\r\n\r\n"
        while sep not in buf and len(buf) < _MAX_HEADER_BYTES:
            chunk = tls_sock.recv(4096)
            if not chunk:
                return
            buf += chunk
        sep_idx = buf.find(sep)
        if sep_idx == -1:
            _send_http_json(tls_sock, 400, "Bad Request", {"error": "malformed_http"})
            return
        header_lines = buf[:sep_idx].decode("ascii", errors="strict").split("\r\n")
        req_m = _HTTP_REQ_RE.match(header_lines[0])
        if not req_m:
            _send_http_json(tls_sock, 400, "Bad Request", {"error": "malformed_request_line"})
            return
        method, path = req_m.group(1), req_m.group(2)
        headers: dict[str, str] = {}
        for line in header_lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        if "chunked" in headers.get("transfer-encoding", "").lower():
            _send_http_json(tls_sock, 400, "Bad Request", {"error": "unsupported_transfer_encoding"})
            return

        if target == ("www.googleapis.com", 443):
            if method != "GET" or path != "/oauth2/v2/userinfo":
                _send_http_json(tls_sock, 403, "Forbidden", {"error": "forbidden"})
                return
            if "content-length" in headers:
                try:
                    if int(headers["content-length"]) != 0:
                        _send_http_json(tls_sock, 400, "Bad Request", {"error": "unexpected_body"})
                        return
                except ValueError:
                    _send_http_json(tls_sock, 400, "Bad Request", {"error": "invalid_content_length"})
                    return
            status, reason, payload = userinfo_handler(headers)
            _send_http_json(tls_sock, status, reason, payload)
            return

        if method != "POST" or path != "/token":
            _send_http_json(tls_sock, 403, "Forbidden", {"error": "forbidden"})
            return
        try:
            content_len = int(headers.get("content-length", ""))
        except ValueError:
            _send_http_json(tls_sock, 400, "Bad Request", {"error": "missing_content_length"})
            return
        if not (0 <= content_len <= _MAX_BODY_BYTES):
            _send_http_json(tls_sock, 400, "Bad Request", {"error": "invalid_content_length"})
            return
        body = buf[sep_idx + len(sep) :]
        while len(body) < content_len:
            chunk = tls_sock.recv(min(4096, content_len - len(body)))
            if not chunk:
                return
            body += chunk
        body = body[:content_len]

        ctype = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if ctype != "application/x-www-form-urlencoded":
            _send_http_json(tls_sock, 400, "Bad Request", {"error": "unsupported_content_type"})
            return
        params = urllib.parse.parse_qs(body.decode("utf-8", errors="strict"), keep_blank_values=True)
        status, reason, payload = token_handler(params, headers)
        _send_http_json(tls_sock, status, reason, payload)
    except (OSError, UnicodeDecodeError, ValueError, ssl.SSLError):
        pass
    finally:
        try:
            tls_sock.close()
        except OSError:
            pass


def _write_bytes_atomic(target: Path, data: bytes, *, mode: int = 0o600) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _path_exists_nofollow(path: Path) -> bool:
    try:
        os.lstat(path)
        return True
    except OSError:
        return False


def _safe_read_mailbox_json(path: Path) -> tuple[bool, dict[str, object] | None]:
    """Read a regular non-symlink JSON object from ``path``; returns ``(is_safe_file, obj)``."""
    fd = -1
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_BODY_BYTES:
            return False, None
        with os.fdopen(fd, "rb") as f:
            fd = -1
            raw = f.read(_MAX_BODY_BYTES + 1)
    except OSError:
        return False, None
    finally:
        if fd != -1:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(raw) > _MAX_BODY_BYTES:
        return True, None
    try:
        obj = json.loads(raw.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, ValueError):
        return True, None
    return True, obj if isinstance(obj, dict) else None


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


class _AgyOAuthBase:
    """Shared host-RAM OAuth token refresher and userinfo policy for socket and mailbox proxies."""

    def __init__(
        self,
        *,
        oauth_token_json: str | None = None,
        token_exchanger: Callable[[bytes, dict[str, str]], tuple[int, bytes]] | None = None,
        userinfo_fetcher: Callable[[dict[str, str]], tuple[int, bytes]] | None = None,
    ) -> None:
        self._token_exchanger = token_exchanger or _default_token_exchanger
        self._userinfo_fetcher = userinfo_fetcher or _default_userinfo_fetcher
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self.allowed_count = 0
        self.rejected_count = 0
        self.refresh_count = 0
        self._stopped = False

        self.placeholder_refresh_token = ""
        self.stub_token_json = ""
        self._real_refresh_token: str | None = None
        self._cached_access_token: str | None = None
        self._cached_token_type = "Bearer"
        self._cached_expiry_ts: float | None = None

        if oauth_token_json is not None:
            parsed = json.loads(oauth_token_json)
            if not isinstance(parsed, dict):
                raise ValueError("Antigravity OAuth token JSON must be an object")
            tok = parsed.get("token") if isinstance(parsed.get("token"), dict) else {}
            rt = tok.get("refresh_token")
            self._real_refresh_token = rt if isinstance(rt, str) and rt else None
            at = tok.get("access_token")
            self._cached_access_token = at if isinstance(at, str) and at else None
            tt = tok.get("token_type")
            if isinstance(tt, str) and tt.strip():
                self._cached_token_type = tt.strip()
            self._cached_expiry_ts = _parse_expiry_ts(tok.get("expiry"))
            self.placeholder_refresh_token = f"tauceti-host-managed-{secrets.token_hex(16)}"
            stub_obj: dict[str, object] = {k: parsed[k] for k in _STUB_META_KEYS if k in parsed}
            stub_obj["token"] = {
                "access_token": "",
                "token_type": self._cached_token_type,
                "expiry": "2020-01-01T00:00:00Z",
                "refresh_token": self.placeholder_refresh_token,
            }
            self.stub_token_json = json.dumps(stub_obj)

    @staticmethod
    def _extract_authorization(req_headers: object) -> str | None:
        if not isinstance(req_headers, dict):
            return None
        for hk, hv in req_headers.items():
            if isinstance(hk, str) and hk.lower() == "authorization" and isinstance(hv, str):
                return hv
        return None

    def _validate_and_exchange_token(self, params: object, req_headers: object) -> tuple[int, str, dict[str, object]]:
        if not isinstance(params, dict):
            return 400, "Bad Request", {"error": "invalid_request"}
        rt_vals = params.get("refresh_token")
        if (
            params.get("grant_type") != ["refresh_token"]
            or not isinstance(rt_vals, list)
            or len(rt_vals) != 1
            or not isinstance(rt_vals[0], str)
            or not hmac.compare_digest(rt_vals[0], self.placeholder_refresh_token)
        ):
            return 400, "Bad Request", {"error": "invalid_grant"}

        with self._refresh_lock:
            now = time.time()
            if (
                self._cached_access_token
                and self._cached_expiry_ts is not None
                and self._cached_expiry_ts - now > _TOKEN_CACHE_SKEW_S
            ):
                return (
                    200,
                    "OK",
                    {
                        "access_token": self._cached_access_token,
                        "expires_in": max(1, int(self._cached_expiry_ts - now)),
                        "token_type": self._cached_token_type,
                    },
                )
            if not self._real_refresh_token:
                return 400, "Bad Request", {"error": "invalid_grant"}

            up_params: dict[str, list[str]] = {
                "grant_type": ["refresh_token"],
                "refresh_token": [self._real_refresh_token],
            }
            for key, vals in params.items():
                if key not in _ALLOWED_TOKEN_PARAMS or key in ("grant_type", "refresh_token"):
                    continue
                if (
                    isinstance(vals, list)
                    and 1 <= len(vals) <= 2
                    and all(isinstance(v, str) and len(v) <= 1024 for v in vals)
                ):
                    up_params[key] = list(vals)

            up_body = urllib.parse.urlencode(up_params, doseq=True).encode("utf-8")
            up_headers = {"Content-Type": "application/x-www-form-urlencoded"}
            auth = self._extract_authorization(req_headers)
            if (
                auth is not None
                and auth.startswith("Basic ")
                and len(auth) <= 2048
                and "\r" not in auth
                and "\n" not in auth
            ):
                up_headers["Authorization"] = auth

            try:
                status, raw_resp = self._token_exchanger(up_body, up_headers)
            except OSError:
                return 502, "Bad Gateway", {"error": "upstream_unavailable"}

            try:
                resp_obj = json.loads(raw_resp.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                resp_obj = None

            if status != 200:
                out_err: dict[str, object] = {"error": "upstream_refresh_failed"}
                if isinstance(resp_obj, dict) and isinstance(resp_obj.get("error"), str):
                    out_err["error"] = resp_obj["error"]
                if isinstance(resp_obj, dict) and isinstance(resp_obj.get("error_description"), str):
                    out_err["error_description"] = resp_obj["error_description"]
                out_status = status if 400 <= status < 500 else 502
                out_reason = (
                    "Bad Request" if out_status == 400 else ("Unauthorized" if out_status == 401 else "Bad Gateway")
                )
                return out_status, out_reason, out_err

            if (
                not isinstance(resp_obj, dict)
                or not isinstance(resp_obj.get("access_token"), str)
                or not resp_obj["access_token"]
            ):
                return 502, "Bad Gateway", {"error": "invalid_upstream_response"}

            try:
                expires_in = max(1, int(resp_obj.get("expires_in") or 3599))
            except (TypeError, ValueError):
                expires_in = 3599
            tok_type = resp_obj.get("token_type")
            tok_type_str = (
                tok_type.strip() if isinstance(tok_type, str) and tok_type.strip() else self._cached_token_type
            )

            self._cached_access_token = resp_obj["access_token"]
            self._cached_token_type = tok_type_str
            self._cached_expiry_ts = time.time() + expires_in
            rotated_rt = resp_obj.get("refresh_token")
            if isinstance(rotated_rt, str) and rotated_rt:
                self._real_refresh_token = rotated_rt
            with self._lock:
                self.refresh_count += 1
            return (
                200,
                "OK",
                {
                    "access_token": self._cached_access_token,
                    "expires_in": expires_in,
                    "token_type": self._cached_token_type,
                },
            )

    def _fetch_userinfo(self, req_headers: object) -> tuple[int, str, dict[str, object]]:
        auth_hdr = self._extract_authorization(req_headers) or ""
        if "\r" in auth_hdr or "\n" in auth_hdr:
            return 401, "Unauthorized", {"error": "invalid_token"}
        with self._refresh_lock:
            expected_at = self._cached_access_token
        expected = f"Bearer {expected_at}" if expected_at else ""
        if not expected or not hmac.compare_digest(auth_hdr, expected):
            return 401, "Unauthorized", {"error": "invalid_token"}
        try:
            status, raw_resp = self._userinfo_fetcher({"Authorization": auth_hdr})
        except OSError:
            return 502, "Bad Gateway", {"error": "upstream_unavailable"}
        try:
            resp_obj = json.loads(raw_resp.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            resp_obj = None
        if status != 200:
            out_err: dict[str, object] = {"error": "userinfo_failed"}
            if isinstance(resp_obj, dict) and isinstance(resp_obj.get("error"), str):
                out_err["error"] = resp_obj["error"]
            out_status = status if status in (401, 403) else 502
            out_reason = "Unauthorized" if out_status == 401 else ("Forbidden" if out_status == 403 else "Bad Gateway")
            return out_status, out_reason, out_err
        if not isinstance(resp_obj, dict):
            return 502, "Bad Gateway", {"error": "invalid_upstream_response"}
        return 200, "OK", resp_obj


class AgyOAuthProxy(_AgyOAuthBase):
    """Host-side Unix-socket CONNECT / TLS OAuth token-refresh & userinfo proxy."""

    def __init__(
        self,
        *,
        allowed_targets: frozenset[tuple[str, int]] = ALLOWED_CONNECT_TARGETS,
        connector: Callable[[str, int], socket.socket] | None = None,
        oauth_token_json: str | None = None,
        token_exchanger: Callable[[bytes, dict[str, str]], tuple[int, bytes]] | None = None,
        userinfo_fetcher: Callable[[dict[str, str]], tuple[int, bytes]] | None = None,
        max_conns: int = _MAX_CONNS,
    ) -> None:
        super().__init__(
            oauth_token_json=oauth_token_json,
            token_exchanger=token_exchanger,
            userinfo_fetcher=userinfo_fetcher,
        )
        self.allowed_targets = allowed_targets
        self._connector = connector or _default_connector
        self._conn_sem = threading.BoundedSemaphore(max_conns)

        self.ca_cert_path: Path | None = None
        self._tls_ctx: ssl.SSLContext | None = None
        self._tls_targets: frozenset[tuple[str, int]] = (
            _TLS_OAUTH_TARGETS if oauth_token_json is not None else frozenset()
        )

        tmp_base = Path("/tmp") if Path("/tmp").is_dir() else None
        self.outer_dir = Path(tempfile.mkdtemp(prefix="tct-agy-p-", dir=tmp_base))
        os.chmod(self.outer_dir, 0o700)
        self.mount_dir = self.outer_dir / "d"
        self.mount_dir.mkdir(mode=0o755)
        os.chmod(self.mount_dir, 0o755)
        self.sock_path = self.mount_dir / "p.sock"

        try:
            if oauth_token_json is not None:
                self.ca_cert_path = self.mount_dir / "ca.pem"
                self._tls_ctx = _mint_ephemeral_oauth_tls(self.outer_dir, self.ca_cert_path)

            self._server = _UnixProxyServer(str(self.sock_path), self)
            try:
                self._server.server_bind()
                os.chmod(self.sock_path, 0o666)
                self._server.server_activate()
            except Exception:
                self._server.server_close()
                raise
        except Exception:
            shutil.rmtree(self.outer_dir, ignore_errors=True)
            raise

        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.25},
            name="agy-oauth-proxy",
            daemon=True,
        )
        self._thread.start()

    def mount_specs(self) -> list[str]:
        return [f"{self.mount_dir}:/opt/agy-oauth-proxy:ro"]

    def _handle_oauth_tls_client(self, client: socket.socket, target: tuple[str, int], trailing: bytes) -> None:
        if trailing:
            try:
                client.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            return
        assert self._tls_ctx is not None
        with self._lock:
            self.allowed_count += 1
        try:
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            tls_sock = self._tls_ctx.wrap_socket(client, server_side=True)
        except (OSError, ssl.SSLError):
            return
        _handle_tls_http_request(
            tls_sock,
            target,
            token_handler=self._validate_and_exchange_token,
            userinfo_handler=self._fetch_userinfo,
        )

    def _handle_client(self, client: socket.socket) -> None:
        parsed = _read_connect_header(client)
        if parsed is None:
            with self._lock:
                self.rejected_count += 1
            try:
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            return

        header_bytes, trailing = parsed
        target = _parse_connect_target(header_bytes)
        allowed = self.allowed_targets | (self._tls_targets if self._tls_ctx is not None else frozenset())
        if target is None or target not in allowed:
            with self._lock:
                self.rejected_count += 1
            try:
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            return

        if self._tls_ctx is not None:
            self._handle_oauth_tls_client(client, target, trailing)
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


class AgyOAuthMailboxProxy(_AgyOAuthBase):
    """Host-side file-mailbox RPC proxy for non-Linux Bubble (where virtio-fs drops Unix sockets)."""

    def __init__(
        self,
        *,
        oauth_token_json: str,
        base_dir: Path | None = None,
        token_exchanger: Callable[[bytes, dict[str, str]], tuple[int, bytes]] | None = None,
        userinfo_fetcher: Callable[[dict[str, str]], tuple[int, bytes]] | None = None,
    ) -> None:
        super().__init__(
            oauth_token_json=oauth_token_json,
            token_exchanger=token_exchanger,
            userinfo_fetcher=userinfo_fetcher,
        )
        if base_dir is not None:
            base_dir.mkdir(parents=True, exist_ok=True)
        self.outer_dir = Path(tempfile.mkdtemp(prefix="agy-oauth-mb-", dir=base_dir))
        os.chmod(self.outer_dir, 0o700)
        self.inbox_dir = self.outer_dir / "inbox"
        self.outbox_dir = self.outer_dir / "outbox"
        self.inbox_dir.mkdir(mode=0o700)
        self.outbox_dir.mkdir(mode=0o700)
        os.chmod(self.inbox_dir, 0o700)
        os.chmod(self.outbox_dir, 0o700)

        self._stop_event = threading.Event()
        self._thread = threading.Thread(
            target=self._serve_mailbox,
            name="agy-oauth-mailbox",
            daemon=True,
        )
        self._thread.start()

    def mount_specs(self) -> list[str]:
        return [
            f"{self.inbox_dir}:/opt/agy-oauth-proxy/inbox:rw",
            f"{self.outbox_dir}:/opt/agy-oauth-proxy/outbox:ro",
        ]

    def _serve_mailbox(self) -> None:
        reply_times: dict[str, float] = {}
        seen_stems: set[str] = set()
        while not self._stop_event.is_set():
            now = time.monotonic()
            try:
                outbox_entries = list(os.scandir(self.outbox_dir))
            except OSError:
                outbox_entries = []
            for entry in outbox_entries:
                name = entry.name
                if not name.endswith(".reply"):
                    continue
                stem = name[:-6]
                req_present = _path_exists_nofollow(self.inbox_dir / f"{stem}.request")
                created_at = reply_times.get(name)
                if created_at is None:
                    reply_times[name] = now
                    created_at = now
                if not req_present or (now - created_at) > _MAILBOX_REPLY_TTL_S:
                    try:
                        os.unlink(entry.path)
                    except OSError:
                        pass
                    reply_times.pop(name, None)

            for stem in list(seen_stems):
                if not _path_exists_nofollow(self.inbox_dir / f"{stem}.request"):
                    seen_stems.discard(stem)

            if len(reply_times) < _MAILBOX_MAX_INFLIGHT:
                try:
                    inbox_entries = list(os.scandir(self.inbox_dir))
                except OSError:
                    inbox_entries = []
                for entry in inbox_entries:
                    if self._stop_event.is_set() or len(reply_times) >= _MAILBOX_MAX_INFLIGHT:
                        break
                    if not _MAILBOX_REQ_RE.match(entry.name):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    stem = entry.name[:-8]
                    if stem in seen_stems:
                        continue
                    reply_name = f"{stem}.reply"
                    reply_path = self.outbox_dir / reply_name
                    if _path_exists_nofollow(reply_path):
                        seen_stems.add(stem)
                        continue
                    safe, req = _safe_read_mailbox_json(Path(entry.path))
                    if not safe:
                        continue
                    seen_stems.add(stem)
                    if req is None:
                        with self._lock:
                            self.rejected_count += 1
                        status, reason, payload = 400, "Bad Request", {"error": "malformed_request"}
                    else:
                        action = req.get("action")
                        if action == "token":
                            with self._lock:
                                self.allowed_count += 1
                            status, reason, payload = self._validate_and_exchange_token(
                                req.get("params"), req.get("headers")
                            )
                        elif action == "userinfo":
                            with self._lock:
                                self.allowed_count += 1
                            status, reason, payload = self._fetch_userinfo(req.get("headers"))
                        else:
                            with self._lock:
                                self.rejected_count += 1
                            status, reason, payload = 403, "Forbidden", {"error": "forbidden"}
                    try:
                        _write_bytes_atomic(
                            reply_path,
                            json.dumps({"status": status, "reason": reason, "payload": payload}).encode("utf-8"),
                            mode=0o600,
                        )
                        reply_times[reply_name] = time.monotonic()
                    except OSError:
                        pass

            self._stop_event.wait(_MAILBOX_POLL_S)

    def stop(self) -> None:
        """Stop the mailbox polling thread and remove its staging directory."""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
        self._stop_event.set()
        if self._thread.is_alive():
            self._thread.join(timeout=2.0)
        shutil.rmtree(self.outer_dir, ignore_errors=True)

    def __enter__(self) -> AgyOAuthMailboxProxy:
        return self

    def __exit__(self, *_exc) -> None:
        self.stop()


def start_agy_oauth_proxy(
    *, oauth_token_json: str | None = None, base_dir: Path | None = None
) -> AgyOAuthProxy | AgyOAuthMailboxProxy | None:
    """Start the host OAuth proxy (Unix socket on Linux, file-mailbox RPC on non-Linux hosts)."""
    if sys.platform.startswith("linux"):
        return AgyOAuthProxy(oauth_token_json=oauth_token_json)
    if oauth_token_json is None:
        return None
    return AgyOAuthMailboxProxy(oauth_token_json=oauth_token_json, base_dir=base_dir)


def scrub_hook_command(payload: object) -> dict[str, object]:
    """Rewrite `run_command` via PreToolUse `overwrite` so child tools don't inherit OAuth proxy env."""
    if not isinstance(payload, dict):
        return {"decision": "allow"}
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return {"decision": "allow"}
    args = tool_call.get("args")
    if not isinstance(args, dict):
        return {"decision": "allow"}
    cmd = args.get("CommandLine")
    if not isinstance(cmd, str) or not cmd.strip() or "\x00" in cmd:
        return {"decision": "allow"}
    shell = "/bin/bash" if os.path.isfile("/bin/bash") else "/bin/sh"
    wrapped = (
        "env -u HTTPS_PROXY -u https_proxy -u HTTP_PROXY -u http_proxy "
        "-u NO_PROXY -u no_proxy -u SSL_CERT_FILE -u TAUCETI_AGY_OAUTH_PROXY "
        f"-u TAUCETI_AGY_OAUTH_CA_FILE -- {shell} -c " + shlex.quote(cmd)
    )
    return {"decision": "allow", "overwrite": {"CommandLine": wrapped}}


def _write_url_atomic(url_file: Path, url: str) -> None:
    url_file.parent.mkdir(parents=True, exist_ok=True)
    _write_bytes_atomic(url_file, (url + "\n").encode("utf-8"), mode=0o600)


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


def _serve_loopback_server(srv: _LoopbackServer, url_file: str, stop_event: threading.Event | None) -> None:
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
    _serve_loopback_server(srv, url_file, stop_event)


def _mailbox_rpc(
    inbox_dir: Path,
    outbox_dir: Path,
    request: dict[str, object],
    *,
    timeout: float = _MAILBOX_RPC_TIMEOUT_S,
) -> tuple[int, str, dict[str, object]]:
    req_id = secrets.token_hex(16)
    tmp_path = inbox_dir / f".{req_id}.tmp"
    req_path = inbox_dir / f"{req_id}.request"
    reply_path = outbox_dir / f"{req_id}.reply"
    try:
        fd = os.open(tmp_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(json.dumps(request).encode("utf-8"))
        os.replace(tmp_path, req_path)

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if reply_path.is_file():
                try:
                    data = json.loads(reply_path.read_text(encoding="utf-8"))
                    if (
                        isinstance(data, dict)
                        and isinstance(data.get("status"), int)
                        and isinstance(data.get("payload"), dict)
                    ):
                        reason = data.get("reason")
                        return (
                            int(data["status"]),
                            reason if isinstance(reason, str) and reason else "OK",
                            data["payload"],
                        )
                except (OSError, ValueError):
                    pass
            time.sleep(_MAILBOX_CLIENT_POLL_S)
        return 504, "Gateway Timeout", {"error": "mailbox_timeout"}
    except OSError:
        return 502, "Bad Gateway", {"error": "mailbox_io_error"}
    finally:
        for p in (req_path, tmp_path):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass


class _MailboxBridgeHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        sem: threading.BoundedSemaphore = self.server.conn_sem  # type: ignore[attr-defined]
        tls_ctx: ssl.SSLContext = self.server.tls_ctx  # type: ignore[attr-defined]
        inbox_dir: Path = self.server.inbox_dir  # type: ignore[attr-defined]
        outbox_dir: Path = self.server.outbox_dir  # type: ignore[attr-defined]
        if not sem.acquire(blocking=False):
            return
        try:
            parsed = _read_connect_header(self.request)
            if parsed is None:
                try:
                    self.request.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                except OSError:
                    pass
                return
            header_bytes, trailing = parsed
            target = _parse_connect_target(header_bytes)
            if target is None or target not in _TLS_OAUTH_TARGETS:
                try:
                    self.request.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                except OSError:
                    pass
                return
            if trailing:
                try:
                    self.request.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                except OSError:
                    pass
                return
            try:
                self.request.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                tls_sock = tls_ctx.wrap_socket(self.request, server_side=True)
            except (OSError, ssl.SSLError):
                return
            _handle_tls_http_request(
                tls_sock,
                target,
                token_handler=lambda params, hdrs: _mailbox_rpc(
                    inbox_dir, outbox_dir, {"action": "token", "params": params, "headers": hdrs}
                ),
                userinfo_handler=lambda hdrs: _mailbox_rpc(
                    inbox_dir, outbox_dir, {"action": "userinfo", "headers": hdrs}
                ),
            )
        finally:
            sem.release()


def run_mailbox_bridge(
    inbox_dir: str,
    outbox_dir: str,
    url_file: str,
    ca_out: str,
    *,
    stop_event: threading.Event | None = None,
    max_conns: int = _MAX_CONNS,
) -> None:
    """Terminate ephemeral OAuth TLS on 127.0.0.1:<ephemeral> and RPC to the host over inbox/outbox."""
    ca_path = Path(ca_out)
    ca_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="tct-agy-mb-tls-") as work_dir:
        os.chmod(work_dir, 0o700)
        tls_ctx = _mint_ephemeral_oauth_tls(Path(work_dir), ca_path, ca_mode=0o600)
        srv = _LoopbackServer(("127.0.0.1", 0), _MailboxBridgeHandler)
        srv.conn_sem = threading.BoundedSemaphore(max_conns)  # type: ignore[attr-defined]
        srv.tls_ctx = tls_ctx  # type: ignore[attr-defined]
        srv.inbox_dir = Path(inbox_dir)  # type: ignore[attr-defined]
        srv.outbox_dir = Path(outbox_dir)  # type: ignore[attr-defined]
        _serve_loopback_server(srv, url_file, stop_event)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) == 3 and args[0] == "forward":
        run_loopback_forwarder(args[1], args[2])
        return 0
    if len(args) == 5 and args[0] == "mailbox-bridge":
        run_mailbox_bridge(args[1], args[2], args[3], args[4])
        return 0
    if len(args) == 1 and args[0] == "scrub-hook":
        try:
            payload = json.load(sys.stdin)
        except Exception:
            payload = None
        print(json.dumps(scrub_hook_command(payload)))
        return 0
    print(
        "usage: agy_oauth_proxy.py forward <unix_sock> <url_file> "
        "| mailbox-bridge <inbox> <outbox> <url_file> <ca_out> | scrub-hook",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
