"""Lightweight local Unix-socket daemon for `bin/xread`.

Why this exists:
    Each standalone CLI invocation starts a fresh Python process, drops its
    TLS keep-alive sockets and starts with a cold in-memory L1 cache.  When an
    agent (or a user in Muse) invokes `bin/xread` repeatedly, keeping a tiny
    local worker warm on a private Unix domain socket gives CLI calls the same
    persistent keep-alive pool and L1 RAM cache as the MCP server — with zero
    configuration required.

Lifecycle & safety:
    * Auto-started lazily by `bin/xread` on the first command.
    * Private socket at `~/.xread/daemon.sock` (dir `0700`, socket `0600`).
    * Auto-exits cleanly after `XREAD_DAEMON_IDLE` seconds of inactivity
      (default 600s / 10 minutes) and unlinks its socket file.
    * Detects code updates via `code_fingerprint()` and retires itself so the
      next call spawns a fresh worker automatically.
    * Never makes unsolicited background network requests.
    * Thread-local stdout/stderr capture isolates concurrent CLI requests.
"""
from __future__ import annotations

import io
import json
import os
import signal
import socket
import sys
import threading
import time
from typing import Any, Dict, List, Optional

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None  # type: ignore[assignment]

from . import __version__, cli
from .store import DEFAULT_DIR

DEFAULT_IDLE_SECONDS = 600.0
MAX_REQUEST_BYTES = 1_048_576  # 1 MiB safety cap on incoming JSON line

# Keep in sync with `bin/xread` so both compute the exact same fingerprint
# without `bin/xread` having to import any `xread` modules on the hot path.
FINGERPRINT_FILES = (
    "cli.py",
    "daemon.py",
    "read.py",
    "search.py",
    "filters.py",
    "watch.py",
    "safety.py",
    "model.py",
    "parsers.py",
    "media.py",
    "endpoints/nitter.py",
    "graph.py",
    "store.py",
    "transport.py",
    "endpoints/profile.py",
)

# Network/source env vars baked into the daemon's fingerprint so users behind
# a proxy (e.g. HTTPS_PROXY) still get full daemon acceleration, while
# changing any of these triggers a clean automatic daemon restart.
ENV_FINGERPRINT_KEYS = (
    "XREAD_PROXY",
    "HTTPS_PROXY",
    "https_proxy",
    "XREAD_TOR",
    "XREAD_NITTER_HOSTS",
    "XREAD_SEARXNG_URL",
    "XREAD_EXA",
    "XREAD_TRY_DIRECT_CHALLENGED",
)


def default_socket_path() -> str:
    env = os.environ.get("XREAD_DAEMON_SOCK", "").strip()
    if env:
        return os.path.expanduser(env)
    return os.path.join(DEFAULT_DIR, "daemon.sock")


def code_fingerprint(pkg_dir: Optional[str] = None) -> str:
    """Fast stat-only fingerprint of core package files + network env to detect changes."""
    root = pkg_dir or os.path.dirname(os.path.realpath(__file__))
    parts = []
    for rel in FINGERPRINT_FILES:
        path = os.path.join(root, rel)
        try:
            st = os.stat(path)
            parts.append(f"{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            parts.append("0:0")
    for key in ENV_FINGERPRINT_KEYS:
        parts.append(f"{key}={os.environ.get(key, '')}")
    return "|".join(parts)


class _ThreadLocalStream:
    """Proxy for sys.stdout / sys.stderr that routes each worker thread to its own buffer."""

    def __init__(self, fallback):
        self._fallback = fallback
        self._local = threading.local()

    def set_buffer(self, buf: Optional[io.StringIO]):
        self._local.buf = buf

    def clear_buffer(self):
        self._local.buf = None

    def _target(self):
        buf = getattr(self._local, "buf", None)
        return buf if buf is not None else self._fallback

    def write(self, s: str) -> int:
        return self._target().write(s)

    def writelines(self, lines):
        return self._target().writelines(lines)

    def flush(self):
        return self._target().flush()

    def isatty(self) -> bool:
        return False

    @property
    def encoding(self) -> str:
        return getattr(self._target(), "encoding", "utf-8") or "utf-8"

    def __getattr__(self, name: str):
        return getattr(self._target(), name)


def _read_json_line(conn: socket.socket, timeout: float = 5.0) -> Optional[Dict[str, Any]]:
    conn.settimeout(timeout)
    chunks: List[bytes] = []
    total = 0
    while True:
        try:
            chunk = conn.recv(4096)
        except OSError:
            return None
        if not chunk:
            break
        nl = chunk.find(b"\n")
        if nl != -1:
            chunks.append(chunk[:nl])
            break
        total += len(chunk)
        if total > MAX_REQUEST_BYTES:
            return None
        chunks.append(chunk)
    raw = b"".join(chunks).strip()
    if not raw:
        return None
    try:
        obj = json.loads(raw.decode("utf-8"))
        return obj if isinstance(obj, dict) else None
    except (UnicodeDecodeError, ValueError):
        return None


def _send_json_line(conn: socket.socket, payload: Dict[str, Any]):
    data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        conn.sendall(data)
    except OSError:
        pass


class DaemonServer:
    """Concurrent Unix-socket server hosting `xread.cli.main` with shared keep-alive & L1 cache."""

    def __init__(
        self,
        sock_path: Optional[str] = None,
        idle_timeout: Optional[float] = None,
        fingerprint: Optional[str] = None,
        dispatch=None,
    ):
        self.sock_path = sock_path or default_socket_path()
        if idle_timeout is None:
            try:
                idle_timeout = float(os.environ.get("XREAD_DAEMON_IDLE", DEFAULT_IDLE_SECONDS))
            except ValueError:
                idle_timeout = DEFAULT_IDLE_SECONDS
        self.idle_timeout = max(0.05, idle_timeout)
        self.fingerprint = fingerprint if fingerprint is not None else code_fingerprint()
        self._dispatch = dispatch or cli.main

        self._lock_fh = None
        self._sock: Optional[socket.socket] = None
        self._bound = False
        self._stop = threading.Event()
        self._state_lock = threading.Lock()
        self._active = 0
        self._last_active = time.monotonic()
        self._threads: List[threading.Thread] = []

        self._orig_stdout = None
        self._orig_stderr = None
        self._tl_stdout: Optional[_ThreadLocalStream] = None
        self._tl_stderr: Optional[_ThreadLocalStream] = None

    def _acquire_lock(self) -> bool:
        parent = os.path.dirname(self.sock_path)
        if parent:
            os.makedirs(parent, mode=0o700, exist_ok=True)
            try:
                os.chmod(parent, 0o700)
            except OSError:
                pass
        lock_path = self.sock_path + ".lock"
        fh = open(lock_path, "a+")
        try:
            os.chmod(lock_path, 0o600)
        except OSError:
            pass
        if fcntl is not None:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                fh.close()
                return False
        self._lock_fh = fh
        return True

    def _release_lock(self):
        fh = self._lock_fh
        self._lock_fh = None
        if fh is None:
            return
        if fcntl is not None:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            fh.close()
        except OSError:
            pass

    def _install_streams(self):
        self._orig_stdout = sys.stdout
        self._orig_stderr = sys.stderr
        self._tl_stdout = _ThreadLocalStream(self._orig_stdout)
        self._tl_stderr = _ThreadLocalStream(self._orig_stderr)
        sys.stdout = self._tl_stdout  # type: ignore[assignment]
        sys.stderr = self._tl_stderr  # type: ignore[assignment]

    def _restore_streams(self):
        if self._orig_stdout is not None:
            sys.stdout = self._orig_stdout
            self._orig_stdout = None
        if self._orig_stderr is not None:
            sys.stderr = self._orig_stderr
            self._orig_stderr = None
        self._tl_stdout = None
        self._tl_stderr = None

    def _wake(self):
        if not self._bound:
            return
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(0.2)
            s.connect(self.sock_path)
        except OSError:
            pass
        finally:
            try:
                s.close()
            except OSError:
                pass

    def stop(self):
        self._stop.set()
        self._wake()

    def _run_argv(self, argv: List[str]) -> Dict[str, Any]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        assert self._tl_stdout is not None and self._tl_stderr is not None
        self._tl_stdout.set_buffer(out_buf)
        self._tl_stderr.set_buffer(err_buf)
        rc = 0
        try:
            rc = int(self._dispatch(argv) or 0)
        except SystemExit as exc:
            code = exc.code
            if code is None:
                rc = 0
            elif isinstance(code, int):
                rc = code
            else:
                err_buf.write(str(code) + "\n")
                rc = 1
        except Exception as exc:  # noqa: BLE001 - isolate daemon from per-request crashes
            err_buf.write(f"[xread daemon] internal error: {type(exc).__name__}: {exc}\n")
            rc = 1
        finally:
            self._tl_stdout.clear_buffer()
            self._tl_stderr.clear_buffer()
        return {
            "rc": rc,
            "stdout": out_buf.getvalue(),
            "stderr": err_buf.getvalue(),
            "daemon": True,
        }

    def _handle_client(self, conn: socket.socket):
        try:
            req = _read_json_line(conn)
            if not req:
                return
            action = req.get("action")
            if action == "ping":
                _send_json_line(conn, {
                    "ok": True,
                    "pid": os.getpid(),
                    "version": __version__,
                    "fingerprint": self.fingerprint,
                })
                return
            if action == "shutdown":
                _send_json_line(conn, {"ok": True, "stopping": True})
                self.stop()
                return

            client_fp = req.get("fingerprint")
            if client_fp and client_fp != self.fingerprint:
                _send_json_line(conn, {"stale": True})
                self.stop()
                return

            argv = req.get("argv")
            if not isinstance(argv, list) or not all(isinstance(x, str) for x in argv):
                _send_json_line(conn, {
                    "rc": 2,
                    "stdout": "",
                    "stderr": "[xread daemon] invalid request argv\n",
                    "daemon": True,
                })
                return

            resp = self._run_argv(argv)
            _send_json_line(conn, resp)
        finally:
            try:
                conn.close()
            except OSError:
                pass
            with self._state_lock:
                self._active = max(0, self._active - 1)
                self._last_active = time.monotonic()

    def bind(self) -> bool:
        """Acquire lock and bind the Unix listening socket. Returns False if another daemon runs."""
        if not hasattr(socket, "AF_UNIX"):
            return False
        if not self._acquire_lock():
            return False
        try:
            if os.path.exists(self.sock_path):
                os.unlink(self.sock_path)
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(self.sock_path)
            try:
                os.chmod(self.sock_path, 0o600)
            except OSError:
                pass
            sock.listen(64)
            sock.settimeout(min(1.0, max(0.05, self.idle_timeout / 4.0)))
            self._sock = sock
            self._bound = True
            return True
        except OSError:
            self._cleanup_socket()
            self._release_lock()
            return False

    def _cleanup_socket(self):
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if self._bound:
            self._bound = False
            try:
                if os.path.exists(self.sock_path):
                    os.unlink(self.sock_path)
            except OSError:
                pass

    def serve_forever(self) -> int:
        if not self._bound and not self.bind():
            return 0
        self._install_streams()
        with self._state_lock:
            self._last_active = time.monotonic()
        try:
            while not self._stop.is_set():
                assert self._sock is not None
                try:
                    conn, _ = self._sock.accept()
                except socket.timeout:
                    with self._state_lock:
                        idle = time.monotonic() - self._last_active
                        active = self._active
                    if active == 0 and idle >= self.idle_timeout:
                        break
                    continue
                except OSError:
                    break

                if self._stop.is_set():
                    try:
                        conn.close()
                    except OSError:
                        pass
                    break

                with self._state_lock:
                    self._active += 1
                    self._last_active = time.monotonic()
                t = threading.Thread(
                    target=self._handle_client, args=(conn,), daemon=True
                )
                self._threads = [x for x in self._threads if x.is_alive()]
                self._threads.append(t)
                t.start()
        finally:
            # Stop accepting new connections immediately; wait briefly for active ones.
            self._cleanup_socket()
            deadline = time.monotonic() + 5.0
            for t in list(self._threads):
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                t.join(timeout=rem)
            self._restore_streams()
            self._release_lock()
        return 0


def main() -> int:
    server = DaemonServer()
    if not server.bind():
        return 0

    def _on_signal(_signum, _frame):
        server.stop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass

    return server.serve_forever()


if __name__ == "__main__":
    raise SystemExit(main())
