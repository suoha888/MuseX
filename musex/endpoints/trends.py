"""Trending topics, assembled from three independent legs.

Legs, in order of preference
---------------------------
1. ``GET https://api.fxtwitter.com/2/trends?count=N``
   The upstream currently answers HTTP 200 with an *empty* ``trends`` array
   (measured), so the status code proves nothing: a leg only counts as a hit
   when it parsed rows.  This is the global board and carries no volumes.
2. ``GET https://trends24.in/{region}/``
   HTML board with real tweet volumes.  The list element's class attribute
   has changed quoting/order before, so the marker is matched loosely and
   the whole page is scanned when the list cannot be located.
3. ``GET https://getdaytrends.com/{region}/``
   HTML table fallback.  Its volumes are rounded K-level approximations and
   are flagged ``volume_approx``; the rendered volume text carries a ``~``.

Selection
---------
When several legs answer, the board with the most rows wins and the winner
is reported in ``source``.  With a region, the regional legs win; the global
FxEmbed board is only used when both regional legs are empty, and that
substitution is stated in ``notes`` so a global board is never passed off as
a regional one.

Snapshots
---------
Every run stores ``{source, ts, items: [name, ...]}`` in the store under
``util.stable_key("trends-snapshot", region)`` for 30 days and diffs it
against the previous snapshot, which yields the per-row ``change`` tag
(``▲3`` / ``▼2`` / ``NEW`` / empty) and the ``dropped`` list of rows that
fell off the board.
"""
from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Optional

from .. import diag, parsers, parsers_aux, util
from ..transport import TransportError
from .base import Ctx, EndpointError, record_parse

NAME = "trends"
CAPABILITY = "trends"
NEEDS_TOR = False

FX2 = "https://api.fxtwitter.com/2"
TRENDS24 = "https://trends24.in"
GETDAYTRENDS = "https://getdaytrends.com"

#: A region slug is a path segment, so it is whitelisted before it is
#: concatenated into a URL.
REGION_RE = re.compile(r"^[a-z0-9-]{2,40}$")
MAX_COUNT = 50
SNAPSHOT_TTL = 30 * 24 * 3600


def trends(ctx, region=None, count=20) -> Dict[str, Any]:
    """Return the current trend board for ``region`` (None means worldwide).

    The result is ``{"items", "source", "region", "notes", "delta"}`` where
    each item carries ``name``, ``rank``, ``volume``, ``volume_text`` and
    ``change`` (the rank movement tag against the previous snapshot).
    """
    count = _clamp_count(count)
    slug = _clean_region(region)
    notes: List[str] = []

    if slug:
        legs = [
            ("trends24", f"{TRENDS24}/{slug}/", _parse_trends24),
            ("getdaytrends", f"{GETDAYTRENDS}/{slug}/", _parse_getdaytrends),
            ("fxembed", f"{FX2}/trends?count={count}", _parse_fxembed),
        ]
        scoped = ("trends24", "getdaytrends")
    else:
        legs = [
            ("fxembed", f"{FX2}/trends?count={count}", _parse_fxembed),
            ("trends24", f"{TRENDS24}/", _parse_trends24),
            ("getdaytrends", f"{GETDAYTRENDS}/", _parse_getdaytrends),
        ]
        scoped = None  # every leg is worldwide here

    results: Dict[str, List[Dict[str, Any]]] = {}
    for source, url, parse in legs:
        items = _run_leg(ctx, source, url, parse, count, notes)
        if items:
            results[source] = items
            if len(items) >= count:
                break

    if not results:
        raise EndpointError(diag.FAILED, "every trends leg returned no rows", None, NAME)

    scoped_results = {s: v for s, v in results.items() if scoped is None or s in scoped}
    if scoped_results:
        chosen_source, chosen = _longest(scoped_results, legs)
    else:
        chosen_source, chosen = _longest(results, legs)
        notes.append(f"no board for {slug}; served the worldwide board instead")

    rows = _normalize(chosen)
    diff = _annotate_changes(ctx, slug, chosen_source, rows, notes)

    return {
        "items": rows,
        "source": chosen_source,
        "region": slug,
        "notes": notes,
        "delta": _delta(rows, diff),
    }


# ------------------------------------------------------------------- helpers


def _clamp_count(count: Any) -> int:
    try:
        value = int(count)
    except (TypeError, ValueError):
        value = 20
    return max(1, min(MAX_COUNT, value))


def _clean_region(region: Any) -> Optional[str]:
    """Validate a region slug; an illegal slug is refused, never concatenated."""
    if region is None:
        return None
    slug = str(region).strip().lower()
    if not slug:
        return None
    if not REGION_RE.match(slug):
        raise EndpointError(
            diag.FAILED,
            f"invalid region slug {slug!r}; expected 2-40 lowercase letters, digits or hyphens",
            None,
            NAME,
        )
    return slug


def _longest(results: Dict[str, List[Dict[str, Any]]], legs) -> tuple:
    """Pick the leg with the most rows; ties go to the earlier leg."""
    order = [name for name, _url, _parse in legs]
    best_source, best_rows = None, []
    for source in order:
        rows = results.get(source)
        if rows and len(rows) > len(best_rows):
            best_source, best_rows = source, rows
    return best_source, best_rows


def _parse_fxembed(resp) -> List[Dict[str, Any]]:
    """Parse the FxEmbed trends payload.  An empty board is a parse miss."""
    try:
        payload = resp.json()
    except (ValueError, AttributeError):
        return []
    if not isinstance(payload, dict):
        return []
    return parsers.from_fx_trends(payload)


def _parse_trends24(resp) -> List[Dict[str, Any]]:
    """Parse a trends24.in board page."""
    return parsers_aux.parse_trends24_html(resp.text())


def _parse_getdaytrends(resp) -> List[Dict[str, Any]]:
    """Parse a getdaytrends.com board page."""
    return parsers_aux.parse_getdaytrends_html(resp.text())


def _run_leg(ctx: Ctx, source: str, url: str, parse, count: int,
             notes: List[str]) -> List[Dict[str, Any]]:
    """Fetch and parse one leg.  A failing leg is reported, never raised."""
    try:
        resp = ctx.transport.get(url, endpoint=NAME, timeout=ctx.slice(20), retries=2,
                                 cache_ttl=600, same_host_only=True)
    except TransportError as exc:
        record_parse(ctx, NAME, False)
        notes.append(f"{source}: {exc.kind} ({exc.detail})"[:200])
        if exc.kind == diag.BUDGET:
            raise EndpointError(diag.BUDGET, f"the {source} leg ran out of the time budget",
                                exc.status, NAME)
        return []
    if not resp.ok:
        record_parse(ctx, NAME, False)
        notes.append(f"{source}: HTTP {resp.status}"[:200])
        return []
    try:
        items = parse(resp)
    except Exception as exc:  # a parser must never take the command down
        record_parse(ctx, NAME, False)
        notes.append(f"{source}: parser failed ({type(exc).__name__})"[:200])
        return []
    record_parse(ctx, NAME, bool(items))
    if not items:
        notes.append(f"{source}: 0 rows (the upstream answered but nothing parsed)")
    return items[:count]


def _normalize(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Give every row the same shape, whatever leg it came from."""
    rows: List[Dict[str, Any]] = []
    for index, item in enumerate(items, 1):
        name = (item or {}).get("name")
        if not name:
            continue
        volume = item.get("volume")
        row: Dict[str, Any] = {
            "name": name,
            "rank": item.get("rank") or index,
            "volume": volume,
            "volume_text": _volume_text(volume, bool(item.get("volume_approx"))),
        }
        if item.get("volume_approx"):
            row["volume_approx"] = True
        if item.get("context"):
            row["context"] = item["context"]
        rows.append(row)
    return rows


def _volume_text(volume: Any, approx: bool) -> Optional[str]:
    """Render a volume for display; approximate values carry a leading ``~``."""
    if volume is None:
        return None
    try:
        number = int(volume)
    except (TypeError, ValueError):
        return None
    return f"~{number:,}" if approx else f"{number:,}"


def _annotate_changes(ctx: Ctx, slug: Optional[str], source: str,
                       rows: List[Dict[str, Any]], notes: List[str]) -> Dict[str, Any]:
    """Diff against the stored snapshot, tag the rows and store the new one.

    Returns the raw diff so the caller can report the rows that fell off.
    """
    store = ctx.store or ctx.transport.store
    key = util.stable_key("trends-snapshot", slug)
    previous = None
    if store is not None:
        try:
            previous = store.cache_get(key)
        except Exception:
            previous = None

    previous_items: List[Any] = []
    previous_source = None
    if isinstance(previous, dict):
        raw_items = previous.get("items")
        if isinstance(raw_items, list):
            previous_items = raw_items
        previous_source = previous.get("source")

    names = [row["name"] for row in rows]
    diff = parsers_aux.diff_snapshots(previous_items, names)

    if previous_items:
        old_rank = {name: i for i, name in enumerate(
            [it.get("name") if isinstance(it, dict) else it for it in previous_items], 1)}
        for row in rows:
            previous_position = old_rank.get(row["name"])
            if previous_position is None:
                row["change"] = "NEW"
                continue
            delta = previous_position - row["rank"]
            row["change"] = f"▲{delta}" if delta > 0 else (f"▼{-delta}" if delta < 0 else "")
    else:
        for row in rows:
            row["change"] = ""
        notes.append("no previous snapshot; rank movement starts from the next run")

    if previous_source and previous_source != source:
        notes.append(f"the previous snapshot came from {previous_source}; the movement crosses two boards")

    if store is not None:
        try:
            store.cache_put(key, {"source": source, "ts": int(time.time()), "items": names},
                            SNAPSHOT_TTL)
        except Exception:
            pass  # a read-only store must not break the command
    return diff


def _delta(rows: List[Dict[str, Any]], diff: Dict[str, Any]) -> Dict[str, Any]:
    """Summarise the row movements for the caller."""
    up = [row for row in rows if str(row.get("change", "")).startswith("▲")]
    down = [row for row in rows if str(row.get("change", "")).startswith("▼")]
    new = [row for row in rows if row.get("change") == "NEW"]
    dropped = diff.get("dropped") or []
    return {
        "up": [{"name": row["name"], "rank": row["rank"], "change": row["change"]} for row in up],
        "down": [{"name": row["name"], "rank": row["rank"], "change": row["change"]} for row in down],
        "new": [{"name": row["name"], "rank": row["rank"]} for row in new],
        "dropped": [{"name": item.get("name"), "rank": item.get("rank")} for item in dropped],
        "dropped_names": [item.get("name") for item in dropped],
    }


def probe(ctx) -> Dict[str, Any]:
    """Liveness check: ask for the worldwide board and require parsed rows.

    An HTTP 200 with an empty list is the current behaviour of the FxEmbed
    trends leg, so a probe that only looks at the status code would report a
    dead endpoint as healthy.
    """
    try:
        result = trends(ctx, None, 5)
    except EndpointError as exc:
        return {"ok": False, "detail": exc.detail or exc.kind}
    except Exception as exc:  # noqa: BLE001 - a probe must never raise
        return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
    items = result.get("items") or []
    if not items:
        return {"ok": False, "detail": "the board answered with no rows"}
    return {"ok": True, "detail": f"{len(items)} rows via {result.get('source')}"}
