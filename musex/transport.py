"""HTTP transport: keep-alive pooling, Tor circuit isolation, redirect policy,
body caps, hard deadlines, retry/backoff, circuit breaking and caching.

Standard library only.  The socket-level pieces (SOCKS5 handshake, CONNECT
tunnel) are implemented here so that Tor isolation works without a third-party
SOCKS library.
"""
from __future__ import annotations

import gzip
import http.client
import json
import os
import socket
import ssl
import threading
import time
import urllib.parse
import zlib
from typing import Dict, Optional, Tuple

from . import diag, util
from .store import Store, default_store

MAX_BODY = 5_000_000
MAX_REDIRECTS = 5
MAX_IDLE_PER_HOST = 8
MAX_IDLE_AGE = 45.0     # discard pooled sockets before upstream idle close (~60s)
DEFAULT_TIMEOUT = 15.0

_TLS_CTX = None
_TLS_LOCK = threading.Lock()


def tls_context() -> ssl.SSLContext:
    global _TLS_CTX
    with _TLS_LOCK:
        if _TLS_CTX is None:
            ctx = ssl.create_default_context()
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            _TLS_CTX = ctx
        return _TLS_CTX


# ------------------------------------------------------------------- proxies


def tor_address() -> Optional[Tuple[str, int]]:
    """Return the SOCKS5 endpoint for Tor, or None when unavailable."""
    raw = os.environ.get("MUSEX_TOR", "127.0.0.1:9050").strip()
    if not raw or raw.lower() in ("0", "off", "none", "false"):
        return None
    host, _, port = raw.rpartition(":")
    try:
        return host or "127.0.0.1", int(port)
    except ValueError:
        return None


_TOR_CACHE_LOCK = threading.Lock()
_TOR_CACHE: Tuple[Optional[Tuple[str, int]], float, bool] = (None, 0.0, False)
_TOR_CACHE_TTL = 5.0


def tor_reachable(timeout: float = 1.5) -> bool:
    """Actually connect to the SOCKS port (cached briefly per process).

    The default address makes Tor look configured even when nothing is
    listening.  Caching for a few seconds prevents concurrent search legs
    from probing the same port repeatedly within one command.
    """
    global _TOR_CACHE
    addr = tor_address()
    if addr is None:
        return False
    now = time.monotonic()
    with _TOR_CACHE_LOCK:
        cached_addr, cached_at, cached_ok = _TOR_CACHE
        if cached_addr == addr and (now - cached_at) < _TOR_CACHE_TTL:
            return cached_ok
    ok = False
    try:
        sock = socket.create_connection(addr, timeout=timeout)
        sock.close()
        ok = True
    except OSError:
        ok = False
    with _TOR_CACHE_LOCK:
        _TOR_CACHE = (addr, time.monotonic(), ok)
    return ok


def env_proxy() -> Optional[Tuple[str, int]]:
    for name in ("MUSEX_PROXY", "HTTPS_PROXY", "https_proxy"):
        raw = os.environ.get(name, "").strip()
        if not raw:
            continue
        raw = raw.split("://", 1)[-1]
        host, _, port = raw.rpartition(":")
        try:
            return host or "127.0.0.1", int(port)
        except ValueError:
            continue
    return None


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("socket closed during handshake")
        buf += chunk
    return buf


def socks5_connect(proxy, dest_host: str, dest_port: int, timeout: float,
                   username: Optional[str] = None) -> socket.socket:
    """Open a SOCKS5 tunnel to `dest_host`.

    The destination is sent as a domain name (ATYP=3), so the proxy resolves
    it — the "socks5h" behaviour.  When `username` is given, RFC 1929
    username/password auth is negotiated; Tor treats a fresh username as a
    request for a fresh circuit, which is how per-request circuit isolation is
    achieved.
    """
    phost, pport = proxy
    sock = socket.create_connection((phost, pport), timeout=timeout)
    sock.settimeout(timeout)
    try:
        methods = b"\x00\x02" if username else b"\x00"
        sock.sendall(b"\x05" + bytes([len(methods)]) + methods)
        ver, chosen = _recv_exact(sock, 2)
        if ver != 5:
            raise ConnectionError(f"bad SOCKS version {ver}")
        if chosen == 0xFF:
            raise ConnectionError("SOCKS proxy rejected all auth methods")
        if chosen == 2:
            u = (username or "").encode()
            p = b"x"
            sock.sendall(b"\x01" + bytes([len(u)]) + u + bytes([len(p)]) + p)
            _, status = _recv_exact(sock, 2)
            if status != 0:
                raise ConnectionError("SOCKS username auth rejected")
        host_b = dest_host.encode("idna")
        sock.sendall(
            b"\x05\x01\x00\x03" + bytes([len(host_b)]) + host_b + dest_port.to_bytes(2, "big")
        )
        ver, reply, _rsv, atyp = _recv_exact(sock, 4)
        if reply != 0:
            raise ConnectionError(f"SOCKS connect failed with reply {reply}")
        if atyp == 1:
            _recv_exact(sock, 4)
        elif atyp == 3:
            n = _recv_exact(sock, 1)[0]
            _recv_exact(sock, n)
        elif atyp == 4:
            _recv_exact(sock, 16)
        _recv_exact(sock, 2)
        return sock
    except Exception:
        sock.close()
        raise


def connect_tunnel(proxy, dest_host: str, dest_port: int, timeout: float) -> socket.socket:
    """Open an HTTP CONNECT tunnel through a forward proxy."""
    phost, pport = proxy
    sock = socket.create_connection((phost, pport), timeout=timeout)
    sock.settimeout(timeout)
    try:
        req = (
            f"CONNECT {dest_host}:{dest_port} HTTP/1.1\r\n"
            f"Host: {dest_host}:{dest_port}\r\n"
            f"Proxy-Connection: keep-alive\r\n\r\n"
        )
        sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("proxy closed during CONNECT")
            buf += chunk
            if len(buf) > 65536:
                raise ConnectionError("CONNECT response too large")
        status_line = buf.split(b"\r\n", 1)[0]
        if b" 200" not in status_line:
            raise ConnectionError(f"proxy refused CONNECT: {status_line[:80]!r}")
        return sock
    except Exception:
        sock.close()
        raise


# --------------------------------------------------------------- connection


class _Conn(http.client.HTTPConnection):
    """HTTP/1.1 connection with a pluggable dialer and TLS on top of it."""

    def __init__(self, host, port, timeout, *, use_tls: bool, dialer=None, sni=None):
        super().__init__(host, port, timeout=timeout)
        self._use_tls = use_tls
        self._dialer = dialer
        self._sni = sni or host

    def connect(self):
        raw = self._dialer() if self._dialer else socket.create_connection(
            (self.host, self.port), self.timeout
        )
        if self._use_tls:
            try:
                self.sock = tls_context().wrap_socket(raw, server_hostname=self._sni)
            except Exception:
                raw.close()
                raise
        else:
            self.sock = raw


class Response:
    __slots__ = ("status", "headers", "body", "url", "circuit_id", "from_cache", "attempt")

    def __init__(self, status, headers, body, url, circuit_id=None, from_cache=False):
        self.status = status
        self.headers = headers
        self.body = body
        self.url = url
        self.circuit_id = circuit_id
        self.from_cache = from_cache
        self.attempt: Optional[diag.Attempt] = None

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def header(self, name, default=None):
        for k, v in self.headers:
            if k.lower() == name.lower():
                return v
        return default

    def text(self, limit: Optional[int] = None) -> str:
        try:
            s = self.body.decode("utf-8", "replace")
        except Exception:
            s = repr(self.body[:2000])
        return util.truncate(s, limit)

    def json(self):
        return json.loads(self.body.decode("utf-8", "replace"))


class Budget:
    """A wall-clock budget shared by every request in one command."""

    def __init__(self, seconds: Optional[float]):
        self.deadline = (time.time() + seconds) if seconds else None

    def remaining(self) -> Optional[float]:
        if self.deadline is None:
            return None
        return self.deadline - time.time()

    def expired(self) -> bool:
        r = self.remaining()
        return r is not None and r <= 0

    def slice(self, cap: Optional[float] = None) -> float:
        r = self.remaining()
        if r is None:
            return cap if cap else DEFAULT_TIMEOUT
        if r <= 0:
            return 0.0
        return min(r, cap) if cap else r


class TransportError(Exception):
    def __init__(self, kind: str, detail: str = "", status: Optional[int] = None,
                 partial: bytes = b""):
        super().__init__(detail or kind)
        self.kind = kind
        self.detail = detail
        self.status = status
        # Bytes that arrived before a mid-stream failure.  Upstreams cut large
        # JSON bodies short, and the rows that did arrive are still usable;
        # discarding them forces a full refetch that will truncate again.
        self.partial = partial


# ---------------------------------------------------------------- transport


class Transport:
    def __init__(self, store: Optional[Store] = None, budget: Optional[Budget] = None,
                 user_agent: str = "musex/1.0 (+read-only)"):
        self.store = store or default_store()
        self.budget = budget
        self.ua = user_agent
        self._pool: Dict[Tuple, list] = {}
        self._lock = threading.Lock()

    # --------------------------------------------------------------- pooling
    def _key(self, scheme, host, port, proxy_kind, circuit_id):
        return (scheme, host, port, proxy_kind, circuit_id)

    def _checkout(self, scheme, host, port, proxy_kind, circuit_id, timeout):
        """Take an idle connection for this key, or build one.

        A connection is never handed to two threads at once: http.client
        connections are not thread-safe, and the search legs run concurrently.
        Idle connections live in a per-key list and are checked back in after
        use, so keep-alive still works within a thread.
        """
        key = self._key(scheme, host, port, proxy_kind, circuit_id)
        now = time.monotonic()
        with self._lock:
            bucket = self._pool.get(key)
            while bucket:
                conn, checked_in_at = bucket.pop()
                if conn.sock is not None and (now - checked_in_at) <= MAX_IDLE_AGE:
                    return conn, True
                try:
                    conn.close()
                except Exception:
                    pass
        return self._new_conn(scheme, host, port, proxy_kind, circuit_id, timeout), False

    def _checkin(self, key, conn, discard: bool = False):
        if conn is None:
            return
        if discard or conn.sock is None:
            try:
                conn.close()
            except Exception:
                pass
            return
        with self._lock:
            bucket = self._pool.setdefault(key, [])
            if len(bucket) >= MAX_IDLE_PER_HOST:
                try:
                    conn.close()
                except Exception:
                    pass
                return
            bucket.append((conn, time.monotonic()))

    def _new_conn(self, scheme, host, port, proxy_kind, circuit_id, timeout):
        use_tls = scheme == "https"
        dialer = None
        local = (host or "").lower() in ("127.0.0.1", "localhost", "::1")
        if proxy_kind is None and not local and env_proxy() is not None:
            proxy_kind = "env"
        if proxy_kind == "tor":
            tor = tor_address()
            if tor is None:
                raise TransportError(diag.NETWORK, "no Tor endpoint configured")
            dialer = lambda: socks5_connect(tor, host, port, timeout, username=circuit_id)
        elif proxy_kind == "env":
            proxy = env_proxy()
            if proxy is None:
                raise TransportError(diag.NETWORK, "no environment proxy configured")
            dialer = lambda: connect_tunnel(proxy, host, port, timeout)
        return _Conn(host, port, timeout, use_tls=use_tls, dialer=dialer, sni=host)

    def close(self):
        with self._lock:
            buckets = list(self._pool.values())
            self._pool.clear()
        for bucket in buckets:
            for item in bucket:
                conn = item[0] if isinstance(item, tuple) else item
                try:
                    conn.close()
                except Exception:
                    pass

    # ------------------------------------------------------------- one round
    @staticmethod
    def _do(conn, method, path, headers, body):
        conn.request(method, path, body=body, headers=headers)
        return conn.getresponse()

    def _round(self, method, url, headers, body, timeout, proxy_kind, circuit_id,
               max_bytes: Optional[int] = None):
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme or "https"
        host = parsed.hostname
        port = parsed.port or (443 if scheme == "https" else 80)
        if not host:
            raise TransportError(diag.NETWORK, f"cannot parse host from {url!r}")
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        key = self._key(scheme, host, port, proxy_kind, circuit_id)

        conn, reused = self._checkout(scheme, host, port, proxy_kind, circuit_id, timeout)
        try:
            resp = self._do(conn, method, path, headers, body)
        except (http.client.RemoteDisconnected, http.client.BadStatusLine,
                http.client.HTTPException, ConnectionError, ssl.SSLError,
                socket.timeout, TimeoutError, OSError) as exc:
            self._checkin(key, conn, discard=True)
            if not reused or isinstance(exc, (socket.timeout, TimeoutError, socket.gaierror)):
                if isinstance(exc, (socket.timeout, TimeoutError)):
                    raise TransportError(diag.NETWORK, f"timeout after {timeout:.1f}s") from exc
                raise TransportError(diag.NETWORK, f"{type(exc).__name__}: {exc}") from exc
            # A pooled keep-alive socket went stale (e.g. upstream idle close /
            # TLS EOF); retry once on a fresh socket transparently.
            conn = self._new_conn(scheme, host, port, proxy_kind, circuit_id, timeout)
            try:
                resp = self._do(conn, method, path, headers, body)
            except (socket.timeout, TimeoutError) as exc2:
                self._checkin(key, conn, discard=True)
                raise TransportError(diag.NETWORK, f"timeout after {timeout:.1f}s") from exc2
            except Exception as exc2:
                self._checkin(key, conn, discard=True)
                raise TransportError(diag.NETWORK, f"{type(exc2).__name__}: {exc2}") from exc2
        except Exception:
            self._checkin(key, conn, discard=True)
            raise

        try:
            data = self._read_body(resp, timeout, max_bytes=max_bytes)
        except Exception:
            self._checkin(key, conn, discard=True)
            raise
        self._checkin(key, conn, discard=resp.will_close)

        data = self._decode(resp, data, max_bytes or MAX_BODY)
        headers_out = list(resp.getheaders())
        return Response(resp.status, headers_out, data, url, circuit_id)

    def _read_body(self, resp, timeout, max_bytes: Optional[int] = None) -> bytes:
        cap = max_bytes if max_bytes is not None else MAX_BODY
        chunks = []
        total = 0
        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                # A slow body is a network condition, not the caller's wall
                # clock: classifying it as BUDGET made every retry path give up
                # immediately and killed whole commands ("the time budget ran
                # out while paging the timeline") on accounts whose timeline
                # body is simply large.
                raise TransportError(diag.NETWORK, "body read timed out",
                                     partial=b"".join(chunks))
            if resp.fp is not None:
                try:
                    resp.fp.raw._sock.settimeout(min(remaining, 5.0))
                except Exception:
                    pass
            try:
                chunk = resp.read(65536)
            except (socket.timeout, TimeoutError) as exc:
                raw_partial = b"".join(chunks)
                raise TransportError(diag.NETWORK, "body read timed out",
                                     partial=self._decode_partial(resp, raw_partial, cap)) from exc
            except (http.client.IncompleteRead, ConnectionError, ssl.SSLError) as exc:
                # keep what arrived (including exc.partial from IncompleteRead),
                # streaming-decompressed so downstream JSON salvage can read it.
                tail = getattr(exc, "partial", b"") or b""
                raw_partial = b"".join(chunks) + tail
                raise TransportError(diag.NETWORK, f"incomplete body: {exc}",
                                     partial=self._decode_partial(resp, raw_partial, cap)) from exc
            if not chunk:
                break
            total += len(chunk)
            if total > cap:
                raise TransportError(diag.FAILED, f"response exceeded {cap} bytes")
            chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    def _decode_partial(resp, data: bytes, cap: int = MAX_BODY) -> bytes:
        """Bound decoded bytes as well as network bytes, including partial gzip."""
        if not data:
            return b""
        encoding = (resp.getheader("Content-Encoding") or "").lower()
        if "gzip" not in encoding and "deflate" not in encoding:
            return data[:cap]
        try:
            window = 16 + zlib.MAX_WBITS if "gzip" in encoding else zlib.MAX_WBITS
            decoded = bytearray()
            remaining = data
            while remaining:
                dec = zlib.decompressobj(window)
                decoded.extend(dec.decompress(remaining, cap - len(decoded) + 1))
                if len(decoded) > cap or dec.unconsumed_tail:
                    raise TransportError(diag.FAILED, "decompressed response exceeded byte cap")
                remaining = dec.unused_data  # support concatenated gzip members
                if not remaining or not dec.eof:
                    break
            return bytes(decoded)
        except (OSError, zlib.error, EOFError):
            return data[:cap]

    @staticmethod
    def _decode(resp, data: bytes, cap: int = MAX_BODY) -> bytes:
        return Transport._decode_partial(resp, data, cap)

    # ------------------------------------------------------------ public API
    def request(self, method: str, url: str, *, endpoint: str = "",
                headers: Optional[Dict[str, str]] = None, body: Optional[bytes] = None,
                timeout: Optional[float] = None, retries: int = 2,
                proxy: Optional[str] = None, isolation: bool = False,
                circuit_id: Optional[str] = None,
                cache_ttl: Optional[int] = None, allow_redirect: bool = True,
                same_host_only: bool = True, extra_redirect_hosts: Tuple[str, ...] = (),
                record_health: bool = True,
                max_bytes: Optional[int] = None) -> Response:
        """Perform one request with the full policy stack applied.

        proxy:      None | "tor" | "env"
        isolation:  force a fresh Tor circuit for this request
        circuit_id: reuse a specific circuit.  Several requests that must share
                    one circuit (a challenge, its answer, and the page behind
                    it) have to pass the same id, otherwise Tor hands out a new
                    exit and the handshake is void.
        """
        started = time.time()
        attempt = diag.Attempt(endpoint=endpoint or url, url_host=urllib.parse.urlsplit(url).hostname or "")
        if circuit_id is None and isolation:
            circuit_id = util.stable_key("circuit", time.time_ns())[:8]
        attempt.circuit_id = circuit_id

        cache_key = None
        if cache_ttl and method == "GET":
            cache_key = util.stable_key("http", url)
            cached = self.store.cache_get(cache_key)
            if cached is not None:
                r = Response(cached["status"], cached["headers"], bytes.fromhex(cached["body"]),
                             url, circuit_id=None, from_cache=True)
                r.attempt = attempt.finish(diag.OK, cached["status"], "cache hit")
                return r

        if self.store.circuit_open(endpoint) and record_health and endpoint:
            raise TransportError(diag.FAILED, f"circuit open for {endpoint}; parked after repeated failures")

        req_headers = {"User-Agent": self.ua, "Accept": "*/*", "Accept-Encoding": "gzip, deflate",
                       "Connection": "keep-alive"}
        if headers:
            req_headers.update(headers)

        current = url
        redirects = 0
        last_error: Optional[TransportError] = None

        # `attempt` counts failed transport rounds; a redirect is not a failure
        # and must not consume the retry budget.  Folding both into one `for
        # range(retries + 1)` loop made every redirect fail outright at
        # retries=0 (measured on publish.twitter.com -> publish.x.com), which
        # silently removed the oembed read source.
        attempt_index = 0
        while attempt_index <= retries:
            if self.budget and self.budget.expired():
                raise TransportError(diag.BUDGET, "command time budget exhausted")
            per_try = timeout or DEFAULT_TIMEOUT
            if self.budget:
                per_try = self.budget.slice(per_try)
                if per_try <= 0:
                    raise TransportError(diag.BUDGET, "command time budget exhausted")

            try:
                if max_bytes is None:
                    resp = self._round(method, current, req_headers, body, per_try,
                                       proxy, circuit_id)
                else:
                    resp = self._round(method, current, req_headers, body, per_try,
                                       proxy, circuit_id, max_bytes=max_bytes)
            except TransportError as exc:
                last_error = exc
                if attempt_index >= retries or exc.kind == diag.BUDGET:
                    attempt.finish(exc.kind, exc.status, exc.detail)
                    self._note_failure(endpoint, exc.kind, record_health)
                    raise
                attempt_index += 1
                time.sleep(util.jitter(0.6 * (2 ** attempt_index)))
                continue

            if 300 <= resp.status < 400 and allow_redirect:
                location = resp.header("Location")
                if location and redirects < MAX_REDIRECTS:
                    nxt = urllib.parse.urljoin(current, location)
                    if not self._redirect_allowed(current, nxt, same_host_only,
                                                   extra_redirect_hosts):
                        attempt.finish(diag.BLOCKED, resp.status, f"redirect not allowed: {location[:120]}")
                        self._note_failure(endpoint, diag.BLOCKED, record_health)
                        raise TransportError(diag.BLOCKED, f"redirect to {nxt[:120]} rejected by policy")
                    if urllib.parse.urlsplit(current).hostname != urllib.parse.urlsplit(nxt).hostname:
                        # Never forward credentials to a different origin.
                        req_headers = {k: v for k, v in req_headers.items()
                                       if k.lower() not in ("authorization", "cookie", "proxy-authorization", "x-api-key")}
                    current = nxt
                    redirects += 1
                    continue
                if location:
                    attempt.finish(diag.FAILED, resp.status, "too many redirects")
                    self._note_failure(endpoint, diag.FAILED, record_health)
                    raise TransportError(diag.FAILED,
                                         f"more than {MAX_REDIRECTS} redirects from {url[:120]}")

            if resp.status in (429, 500, 502, 503, 504) and attempt_index < retries:
                delay = self._retry_delay(resp, attempt_index)
                if delay is not None and (not self.budget or (self.budget.remaining() or 0) > delay):
                    attempt_index += 1
                    time.sleep(delay)
                    continue

            attempt.finish(diag.classify_http(resp.status) if not resp.ok else diag.OK,
                           resp.status, f"{resp.status}")
            if record_health and endpoint:
                self.store.record(endpoint, resp.ok, attempt.kind, attempt.latency_ms)
            resp.attempt = attempt

            if cache_key and resp.ok:
                self.store.cache_put(cache_key, {
                    "status": resp.status,
                    "headers": resp.headers,
                    "body": resp.body.hex(),
                }, cache_ttl)
            return resp

        attempt.finish(last_error.kind if last_error else diag.FAILED, None,
                       last_error.detail if last_error else "exhausted retries")
        self._note_failure(endpoint, attempt.kind, record_health)
        raise last_error or TransportError(diag.FAILED, "exhausted retries")

    # ------------------------------------------------------------- helpers
    def _note_failure(self, endpoint, kind, record_health):
        if record_health and endpoint:
            self.store.record(endpoint, False, kind, 0)

    @staticmethod
    def _redirect_allowed(current: str, nxt: str, same_host_only: bool,
                          extra_hosts: Tuple[str, ...] = ()) -> bool:
        a, b = urllib.parse.urlsplit(current), urllib.parse.urlsplit(nxt)
        if b.scheme != "https" or b.username is not None or b.password is not None:
            return False
        try:
            if b.port not in (None, 443):
                return False
        except ValueError:
            return False
        if not b.hostname:
            return False
        if not same_host_only:
            return True
        host_a = (a.hostname or "").lower()
        host_b = (b.hostname or "").lower()
        if host_a == host_b:
            return True
        return host_b in {h.lower() for h in extra_hosts}

    @staticmethod
    def _retry_delay(resp, attempt_index: int) -> Optional[float]:
        header = resp.header("Retry-After")
        if header:
            try:
                return max(0.0, min(30.0, float(header)))
            except ValueError:
                pass
        base = 1.0 * (2 ** attempt_index)
        return util.jitter(min(base, 20.0))

    # ---------------------------------------------------------- convenience
    def get(self, url, **kw) -> Response:
        return self.request("GET", url, **kw)

    def post(self, url, **kw) -> Response:
        return self.request("POST", url, **kw)

    def get_json(self, url, **kw):
        resp = self.get(url, **kw)
        try:
            return resp.json()
        except (ValueError, AttributeError) as exc:
            raise TransportError(diag.UPSTREAM_CHANGED,
                                 f"response was not JSON: {exc}") from exc

    def post_json(self, url, payload, **kw):
        body = json.dumps(payload).encode("utf-8")
        headers = dict(kw.pop("headers", None) or {})
        headers.setdefault("Content-Type", "application/json")
        resp = self.request("POST", url, body=body, headers=headers, **kw)
        try:
            return resp.json()
        except (ValueError, AttributeError) as exc:
            raise TransportError(diag.UPSTREAM_CHANGED,
                                 f"response was not JSON: {exc}") from exc
