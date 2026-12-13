"""Pure parsers for the auxiliary (non-X) upstreams.

Covers the three sources behind the ``trends`` and ``hot`` capabilities:
trends24.in (HTML board), getdaytrends.com (HTML table) and the newsnow
JSON API (Chinese platform hot lists).

Every function here is a pure function: text/dict in, list of dicts out.  No
network, no globals, no state.  That is what makes each one testable
against a captured fixture, and it is the only reason an upstream redesign
shows up as a failing fixture instead of a silently empty result.

Tolerance is deliberate: an unexpected structure yields an empty list
rather than an exception, and the caller reports the miss through
``record_parse`` so that a leg which answers HTTP 200 but parses to nothing
stays visible in the diagnostics instead of looking like "no trends today".

Upstream quirks encoded here:

* trends24.in keeps its board in an ``<ol>`` whose class attribute carries
  ``trend-card__list``.  The quoting of that attribute and the order of the
  attributes have changed before, so the marker is matched loosely and the
  whole page is scanned when the list element cannot be located.
* getdaytrends.com renders a table whose volume cell holds a rounded
  K-level approximation ("372.7K tweets").  Those rows are flagged
  ``volume_approx`` so the caller can print them with a ``~``.
* The newsnow API lists items as ``{"title", "url", "mobileUrl"}``; the
  mobile link is used when the canonical one is missing or unusable.
"""
from __future__ import annotations

import html as _html
import re
from typing import Any, Dict, List, Optional

from . import safety, util

# --------------------------------------------------------------------- shared

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

_TRENDS24_SCOPE_RE = re.compile(r"<ol[^>]*trend-card__list[^>]*>(.*?)</ol>", re.S | re.I)
_TRENDS24_ITEM_RE = re.compile(r"<li[^>]*>(.*?)</li>", re.S | re.I)
_TRENDS24_NAME_RE = re.compile(r"trend-link[^>]*>([^<]+)</a>", re.I)
_TRENDS24_COUNT_RE = re.compile(r'data-count="?\s*(\d+)', re.I)
_TRENDS24_TEXT_COUNT_RE = re.compile(r"([0-9][0-9.,]*\s*[KMBkmb]?)\s*(?:posts?|tweets)", re.I)

_GETDAY_ROW_RE = re.compile(
    r"<th[^>]*class\s*=\s*[\"'][^\"']*\bpos\b[^\"']*[\"'][^>]*>.*?</th>\s*"
    r"<td[^>]*class\s*=\s*[\"'][^\"']*\bmain\b[^\"']*[\"'][^>]*>\s*"
    r"<a[^>]*>([^<]+)</a>(.*?)</td>",
    re.S | re.I,
)
_GETDAY_LOOSE_RE = re.compile(r"<td[^>]*>\s*<a[^>]*>([^<]+)</a>(.*?)</td>", re.S | re.I)
_GETDAY_VOL_RE = re.compile(
    r"<span[^>]*class\s*=\s*[\"'][^\"']*\bsmall\b[^\"']*[\"'][^>]*>([^<]+)</span>", re.S | re.I
)


def _clean_text(value: Any, limit: int = 120) -> str:
    """Flatten a scraped fragment into one plain line of text."""
    if value is None:
        return ""
    text = _html.unescape(str(value))
    text = _TAG_RE.sub(" ", text)
    text = _WS_RE.sub(" ", text).strip()
    return text[:limit]


def _volume_from_text(value: Any) -> Optional[int]:
    """Parse a scraped volume such as "1,234 posts" or "372.7K tweets"."""
    text = _clean_text(value, 60)
    if not text:
        return None
    text = re.sub(r"(?i)\b(posts?|tweets?)\b", " ", text)
    text = text.replace(",", " ").strip()
    if not text:
        return None
    return util.parse_count(text)


# ------------------------------------------------------------------- trends24


def parse_trends24_html(html: str) -> List[Dict[str, Any]]:
    """Parse a trends24.in board page into trend rows.

    Returns ``[{"name", "volume", "rank"}]`` with a 1-based rank, or an empty
    list when the page holds no recognisable board.  The tweet count is read
    from the ``data-count`` attribute when present and from the visible
    "1,234 posts" text otherwise; ``volume`` is None when neither is there.
    """
    if not html:
        return []
    scope = html
    found = _TRENDS24_SCOPE_RE.search(html)
    if found:
        scope = found.group(1)
    out: List[Dict[str, Any]] = []
    seen = set()
    for item in _TRENDS24_ITEM_RE.finditer(scope):
        block = item.group(1)
        name_match = _TRENDS24_NAME_RE.search(block)
        if not name_match:
            continue
        name = _clean_text(name_match.group(1))
        if not name or name in seen:
            continue
        seen.add(name)
        volume = None
        count_match = _TRENDS24_COUNT_RE.search(block)
        if count_match:
            volume = util.parse_count(count_match.group(1))
        if volume is None:
            text_match = _TRENDS24_TEXT_COUNT_RE.search(block)
            if text_match:
                volume = util.parse_count(text_match.group(1))
        out.append({"name": name, "volume": volume, "rank": len(out) + 1})
    return out


# -------------------------------------------------------------- getdaytrends


def parse_getdaytrends_html(html: str) -> List[Dict[str, Any]]:
    """Parse a getdaytrends.com board page into trend rows.

    Returns ``[{"name", "volume", "volume_approx"}]``; ``volume_approx`` is
    always True because the site publishes rounded K-level numbers.  An empty
    list is returned when the table cannot be recognised - the caller treats
    that as a parse miss, not as an error.
    """
    if not html:
        return []
    strict = _GETDAY_ROW_RE.search(html)
    rows = _GETDAY_ROW_RE.finditer(html) if strict else _GETDAY_LOOSE_RE.finditer(html)
    loose = not strict
    out: List[Dict[str, Any]] = []
    seen = set()
    for row in rows:
        name = _clean_text(row.group(1))
        if not name or name in seen:
            continue
        rest = row.group(2)
        if loose and "tweet" not in rest.lower():
            continue  # navigation and footer cells carry no volume
        seen.add(name)
        volume = None
        volume_match = _GETDAY_VOL_RE.search(rest)
        if volume_match:
            volume = _volume_from_text(volume_match.group(1))
        out.append({"name": name, "volume": volume, "volume_approx": True})
    return out


# -------------------------------------------------------------------- newsnow


def parse_newsnow(payload: dict) -> List[Dict[str, Any]]:
    """Parse a newsnow platform payload into hot-list rows.

    Returns ``[{"title", "url", "rank"}]``.  Every URL goes through
    ``safety.safe_url``; the mobile link is used when the canonical one is
    missing or rejected.  An unusable URL becomes an empty string rather
    than a dropped row, because the title alone is still worth showing.
    """
    if not isinstance(payload, dict):
        return []
    rows = payload.get("items")
    if not isinstance(rows, list):
        return []
    out: List[Dict[str, Any]] = []
    for rank, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            continue
        title = _clean_text(row.get("title"), 160)
        if not title:
            continue
        url = safety.safe_url(row.get("url") or "") or ""
        if not url:
            url = safety.safe_url(row.get("mobileUrl") or "") or ""
        out.append({"title": title, "url": url, "rank": rank})
    return out


# ------------------------------------------------------------- snapshot diff


def _names(items: Any) -> List[str]:
    """Extract an ordered, de-duplicated list of names from a snapshot."""
    out: List[str] = []
    seen = set()
    if not isinstance(items, (list, tuple)):
        return out
    for item in items:
        name = item.get("name") if isinstance(item, dict) else item
        if not isinstance(name, str):
            continue
        name = name.strip()
        if not name or name in seen:
            continue
        seen.add(name)
        out.append(name)
    return out


def diff_snapshots(old_items: list, new_items: list) -> Dict[str, List[Dict[str, Any]]]:
    """Compare two ranked name lists.

    Accepts plain names or dicts carrying a ``name`` key, so it can be fed
    either the stored snapshot payload or the rendered rows.

    Returns ``{"up", "down", "new", "dropped"}``.  ``up`` and ``down`` carry
    ``{"name", "from", "to", "delta"}`` where ``delta`` is ``from - to`` (so a
    positive delta means the row climbed); ``new`` and ``dropped`` carry
    ``{"name", "rank"}``.
    """
    old = _names(old_items)
    new = _names(new_items)
    old_rank = {name: i for i, name in enumerate(old, 1)}
    new_rank = {name: i for i, name in enumerate(new, 1)}

    up: List[Dict[str, Any]] = []
    down: List[Dict[str, Any]] = []
    added: List[Dict[str, Any]] = []
    for name, rank in new_rank.items():
        previous = old_rank.get(name)
        if previous is None:
            added.append({"name": name, "rank": rank})
            continue
        delta = previous - rank
        entry = {"name": name, "from": previous, "to": rank, "delta": delta}
        if delta > 0:
            up.append(entry)
        elif delta < 0:
            down.append(entry)
    dropped = [{"name": name, "rank": rank} for name, rank in old_rank.items() if name not in new_rank]
    return {"up": up, "down": down, "new": added, "dropped": dropped}
