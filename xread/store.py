"""Persistent state: TTL response cache, endpoint health, circuit breaker.

Backed by sqlite3 from the standard library, so there is no dependency to
install and no file-format to hand-roll.  A missing or corrupt database
degrades to an in-memory store rather than failing the command.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any, Dict, Optional

DEFAULT_DIR = os.path.expanduser("~/.xread")
DEFAULT_PATH = os.path.join(DEFAULT_DIR, "state.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS cache (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    fetched_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS health (
    endpoint        TEXT PRIMARY KEY,
    successes       INTEGER NOT NULL DEFAULT 0,
    failures        INTEGER NOT NULL DEFAULT 0,
    consecutive_bad INTEGER NOT NULL DEFAULT 0,
    last_ok         INTEGER,
    last_bad        INTEGER,
    last_kind       TEXT,
    parse_hits      INTEGER NOT NULL DEFAULT 0,
    parse_misses    INTEGER NOT NULL DEFAULT 0,
    open_until      INTEGER
);
CREATE INDEX IF NOT EXISTS cache_expires ON cache(expires_at);
"""


class Store:
    """Cache + health with an in-memory L1 fast cache.  Safe to share across threads."""

    L1_MAX = 2048

    def __init__(self, path: Optional[str] = None):
        self.path = path or os.environ.get("XREAD_STATE") or DEFAULT_PATH
        self._lock = threading.RLock()
        self._mem: Dict[str, Any] = {}
        self._l1: Dict[str, Any] = {}
        self._conn = self._open()

    # ------------------------------------------------------------------ setup
    def _open(self):
        try:
            parent = os.path.dirname(self.path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            conn = sqlite3.connect(self.path, check_same_thread=False, timeout=5)
            if self.path != ":memory:":
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(SCHEMA)
            conn.commit()
            return conn
        except (sqlite3.Error, OSError):
            # Read-only home, no permission, or a corrupt file: stay in memory.
            return None

    @property
    def persistent(self) -> bool:
        return self._conn is not None

    def _execute(self, sql, args=(), fetch=False):
        if self._conn is None:
            return None
        with self._lock:
            try:
                cur = self._conn.execute(sql, args)
                rows = cur.fetchall() if fetch else None
                self._conn.commit()
                return rows
            except sqlite3.Error:
                return None

    # ------------------------------------------------------------------ cache
    def _l1_put(self, key: str, value: Any, expires_at: int):
        with self._lock:
            if len(self._l1) >= self.L1_MAX and key not in self._l1:
                # Evict oldest inserted key (dict preserves insertion order in 3.7+)
                oldest = next(iter(self._l1), None)
                if oldest is not None:
                    self._l1.pop(oldest, None)
            self._l1[key] = {"value": value, "expires_at": expires_at}

    def cache_get(self, key: str, ttl: Optional[int] = None) -> Optional[Any]:
        if ttl == 0:
            return None
        now = int(time.time())
        if self._conn is None:
            entry = self._mem.get(key)
            if not entry or entry["expires_at"] < now:
                self._mem.pop(key, None)
                return None
            return entry["value"]
        with self._lock:
            hit = self._l1.get(key)
            if hit is not None:
                if hit["expires_at"] >= now:
                    return hit["value"]
                self._l1.pop(key, None)
        rows = self._execute(
            "SELECT value, expires_at FROM cache WHERE key = ?", (key,), fetch=True
        )
        if not rows:
            return None
        value, expires_at = rows[0]
        if expires_at < now:
            self._execute("DELETE FROM cache WHERE key = ?", (key,))
            return None
        try:
            decoded = json.loads(value)
        except (ValueError, TypeError):
            return None
        self._l1_put(key, decoded, expires_at)
        return decoded

    def cache_put(self, key: str, value: Any, ttl: int):
        if ttl <= 0:
            return
        now = int(time.time())
        expires_at = now + ttl
        if self._conn is None:
            self._mem[key] = {"value": value, "expires_at": expires_at}
            return
        try:
            blob = json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            return
        self._l1_put(key, value, expires_at)
        self._execute(
            "INSERT OR REPLACE INTO cache(key, value, fetched_at, expires_at) VALUES (?,?,?,?)",
            (key, blob, now, expires_at),
        )

    def cache_prune(self, limit: int = 5000):
        now = int(time.time())
        with self._lock:
            self._l1.clear()
        if self._conn is None:
            for k in [k for k, v in self._mem.items() if v["expires_at"] < now]:
                self._mem.pop(k, None)
            if len(self._mem) > max(0, limit):
                keep = set(list(self._mem.keys())[-max(0, limit):]) if limit > 0 else set()
                for k in [k for k in self._mem if k not in keep]:
                    self._mem.pop(k, None)
            return
        self._execute("DELETE FROM cache WHERE expires_at < ?", (now,))
        self._execute(
            "DELETE FROM cache WHERE key NOT IN ("
            "SELECT key FROM cache ORDER BY fetched_at DESC LIMIT ?)",
            (max(0, limit),),
        )

    # ----------------------------------------------------------------- health
    def record(self, endpoint: str, ok: bool, kind: str = "", latency_ms: int = 0):
        now = int(time.time())
        row = self._health_row(endpoint)
        successes, failures, consecutive, last_ok, last_bad = row[:5] if row else (0, 0, 0, None, None)
        # A 404 is a fact about one post, not an outage: counting it towards
        # the circuit breaker parked the whole profile/timeline endpoint after
        # a handful of deleted-post lookups (and made a burst of `status`
        # probes look like an outage).  Only conditions that say "this endpoint
        # is unhealthy right now" advance the breaker.
        counts_against_circuit = kind not in ("not_found", "no_credentials")
        if ok:
            successes += 1
            consecutive = 0
            last_ok = now
        else:
            failures += 1
            if counts_against_circuit:
                consecutive += 1
            last_bad = now
        open_until = None
        if consecutive >= CIRCUIT_THRESHOLD:
            open_until = now + CIRCUIT_COOLDOWN
        self._execute(
            "INSERT OR REPLACE INTO health"
            "(endpoint, successes, failures, consecutive_bad, last_ok, last_bad, last_kind, parse_hits, parse_misses, open_until)"
            " VALUES (?,?,?,?,?,?,?,COALESCE((SELECT parse_hits FROM health WHERE endpoint=?),0),"
            "COALESCE((SELECT parse_misses FROM health WHERE endpoint=?),0),?)",
            (endpoint, successes, failures, consecutive, last_ok, last_bad, kind, endpoint, endpoint, open_until),
        )

    def record_parse(self, endpoint: str, hit: bool):
        """Track whether this endpoint's payload actually parsed.

        A leg can answer HTTP 200 and still yield nothing after an upstream
        redesign.  Watching the parse rate catches that before the leg is
        silently useless.
        """
        col = "parse_hits" if hit else "parse_misses"
        self._execute(
            f"UPDATE health SET {col} = {col} + 1 WHERE endpoint = ?", (endpoint,)
        )

    def _health_row(self, endpoint: str):
        rows = self._execute(
            "SELECT successes, failures, consecutive_bad, last_ok, last_bad, "
            "parse_hits, parse_misses, open_until FROM health WHERE endpoint = ?",
            (endpoint,), fetch=True,
        )
        return rows[0] if rows else None

    def health(self, endpoint: str) -> Dict[str, Any]:
        row = self._health_row(endpoint)
        if not row:
            return {"endpoint": endpoint, "known": False}
        successes, failures, consecutive, last_ok, last_bad, hits, misses, open_until = row
        total = successes + failures
        parse_total = hits + misses
        now = int(time.time())
        return {
            "endpoint": endpoint,
            "known": True,
            "success_rate": round(successes / total, 3) if total else None,
            "parse_rate": round(hits / parse_total, 3) if parse_total else None,
            "consecutive_bad": consecutive,
            "last_ok": last_ok,
            "last_bad": last_bad,
            "circuit_open": bool(open_until and open_until > now),
            "reopens_at": open_until if open_until and open_until > now else None,
        }

    def all_health(self):
        rows = self._execute(
            "SELECT endpoint FROM health ORDER BY endpoint", fetch=True
        ) or []
        return [self.health(r[0]) for r in rows]

    def circuit_open(self, endpoint: str) -> bool:
        row = self._health_row(endpoint)
        if not row:
            return False
        open_until = row[7]
        return bool(open_until and open_until > int(time.time()))

    def reset_health(self, endpoint: Optional[str] = None):
        if endpoint:
            self._execute("DELETE FROM health WHERE endpoint = ?", (endpoint,))
        else:
            self._execute("DELETE FROM health")


CIRCUIT_THRESHOLD = 4
CIRCUIT_COOLDOWN = 90   # seconds a tripped endpoint stays parked


_default_store: Optional[Store] = None
_store_lock = threading.Lock()


def default_store() -> Store:
    global _default_store
    with _store_lock:
        if _default_store is None:
            _default_store = Store()
        return _default_store
