"""Shared helpers: id/url parsing, count parsing, time, small utilities.

Nothing in here touches the network.
"""
from __future__ import annotations

import hashlib
import random
import re
import time
from datetime import datetime, timezone

# ---------------------------------------------------------------- identifiers

HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
ID_RE = re.compile(r"^\d{1,25}$")

# x.com / twitter.com / mobile / m / i/web / /statuses/ legacy form / /article/
# ids are 1-25 digits: early posts have very short ids (jack/status/20 is real)
STATUS_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.|mobile\.|m\.)?(?:x|twitter)\.com/"
    r"(?:i/web/)?(?:([A-Za-z0-9_]{1,15})/)?(?:status(?:es)?|article)/(\d{1,25})",
    re.I,
)
_RESERVED_REF_HANDLES = frozenset({"i", "web", "home", "status", "statuses", "article"})
BARE_ID_RE = re.compile(r"^\d{1,25}$")

# mirror hosts that wrap a status URL; treated as a source of the id only
MIRROR_HOSTS = (
    "fxtwitter.com",
    "vxtwitter.com",
    "fixupx.com",
    "twitfix.com",
    "nitter.net",
    "nitter.poast.org",
)

_OEMBED_RE = re.compile(r"publish\.twitter\.com/oembed", re.I)


def parse_ref(value: str):
    """Return (handle_or_None, status_id_or_None) from any accepted form.

    Accepts x.com / twitter.com URLs (all host variants), mirror URLs,
    publish.twitter.com oembed URLs that embed a status URL, and bare ids.
    """
    if not value:
        return None, None
    v = value.strip()
    m = STATUS_URL_RE.search(v)
    if m:
        handle = m.group(1)
        if handle and handle.lower() in _RESERVED_REF_HANDLES:
            handle = None
        return handle, m.group(2)
    if BARE_ID_RE.match(v):
        return None, v
    # oembed / mirror URLs: pull the inner status/article URL if there is one
    if _OEMBED_RE.search(v) or any(h in v for h in MIRROR_HOSTS):
        inner = re.search(r"(?:status(?:es)?|article)[/%2F]+(\d{1,25})", v, re.I)
        if inner:
            handle_m = re.search(r"(?:x|twitter)\.com[/%2F]+([A-Za-z0-9_]{1,15})", v, re.I)
            handle = handle_m.group(1) if handle_m else None
            if handle and handle.lower() in _RESERVED_REF_HANDLES:
                handle = None
            return handle, inner.group(1)
    return None, None


def is_id(value) -> bool:
    return bool(value) and bool(ID_RE.match(str(value)))


def is_handle(value) -> bool:
    return bool(value) and bool(HANDLE_RE.match(str(value)))


def clean_handle(value):
    if not value:
        return None
    v = str(value).lstrip("@").strip()
    return v if is_handle(v) else None


def clean_id(value):
    if value is None:
        return None
    v = str(value).strip()
    return v if is_id(v) else None


def status_url(handle, post_id) -> str:
    return f"https://x.com/{handle or 'i/web'}/status/{post_id}"


# --------------------------------------------------------------------- counts

_COUNT_RE = re.compile(r"^\s*([0-9][0-9.,\s]*)\s*([KMBkmb])?\s*$")
_SUFFIX = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000}


def parse_count(value):
    """Parse an engagement count from any of the shapes upstreams emit.

    Accepts 1234, "1234", "1,234", "1 234", "1.2K", "3.4M", "1.1B".
    Returns int, or None when the value is not a count at all.

    One parser is used by every caller on purpose: ranking and display must
    never disagree about the same number, and a count that parses for display
    but not for ranking silently becomes 0 and sinks the post.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value) if value >= 0 else None
    m = _COUNT_RE.match(str(value))
    if not m:
        return None
    raw, suffix = m.group(1), (m.group(2) or "").lower()
    # "1,234" / "1 234" are thousands separators; "1.2" is a decimal
    digits = raw.replace(",", "").replace(" ", "")
    if digits.count(".") > 1:
        return None
    try:
        number = float(digits)
    except ValueError:
        return None
    if suffix:
        number *= _SUFFIX[suffix]
    return int(number) if number >= 0 else None


def parse_timestamp(value):
    """Return unix seconds (int) from an int, a numeric string or an ISO string."""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    s = str(value).strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    # Twitter's classic format: "Wed Oct 10 20:19:24 +0000 2018"
    try:
        return int(datetime.strptime(s, "%a %b %d %H:%M:%S %z %Y").timestamp())
    except (ValueError, OverflowError):
        pass
    try:
        iso = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except (ValueError, OverflowError):
        return None


def iso_from_ts(ts):
    if not ts:
        return None
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()
    except (ValueError, OSError, OverflowError):
        return None


def age_hours(ts, now=None):
    """Age in hours, or None when the timestamp is unusable."""
    if not ts:
        return None
    now = now if now is not None else time.time()
    try:
        return max(0.0, (now - float(ts)) / 3600.0)
    except (TypeError, ValueError):
        return None


# ----------------------------------------------------------------------- misc


def stable_key(*parts) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(str(p).encode("utf-8", "replace"))
        h.update(b"\x1f")
    return h.hexdigest()[:32]


def jitter(base: float, spread: float = 0.25) -> float:
    """Backoff jitter so parallel legs do not resynchronise."""
    return base * (1.0 + random.uniform(-spread, spread))


def truncate(text, limit):
    if text is None:
        return None
    if limit is None or len(text) <= limit:
        return text
    return text[:limit] + f"…[+{len(text) - limit} chars]"


def dedupe_keep_order(seq):
    seen = set()
    out = []
    for item in seq:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def env_flag(name, default=True):
    """Read a boolean env switch; absent means `default`."""
    import os

    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def start_daemon_tasks(callables):
    """Run callables on daemon threads and return a Queue of `(index, value, exc)`.

    Unlike ``ThreadPoolExecutor.shutdown(wait=False)``, daemon threads never
    trigger Python's ``atexit`` thread join, so early-exit races return and
    exit the CLI immediately without waiting for slow straggler sockets.
    """
    import queue
    import threading

    q: "queue.Queue" = queue.Queue()

    def _run(idx, fn):
        try:
            q.put((idx, fn(), None))
        except Exception as exc:  # noqa: BLE001
            q.put((idx, None, exc))

    for idx, fn in enumerate(callables):
        t = threading.Thread(target=_run, args=(idx, fn), daemon=True)
        t.start()
    return q
