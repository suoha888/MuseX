"""Chinese platform hot lists (Weibo, Zhihu, Bilibili, Douyin, Toutiao, Baidu).

The upstream is the public newsnow API: ``GET
https://newsnow.busiyi.world/api/s?id={upstream id}``.  It is anonymous and
needs no key, but it is a personal aggregation service: it can be slow, it
can answer with an empty list, and it is not covered by any stability
promise.  Every URL it returns is attacker-controlled text and is therefore
pushed through ``safety.safe_url`` before it leaves this module.

Known upstream quirks:

* The payload is ``{"items": [{"title", "url", "mobileUrl"}]}``.  Some
  platforms only fill the mobile link, so it is used as the fallback.
* Titles may contain HTML entities and stray markup; they are flattened to a
  single line before they are handed on.
* The API answers with HTTP 200 and an empty ``items`` array when it has no
  fresh data.  That is a parse miss, and it is reported as such instead of
  being presented as "nothing is trending".
"""
from __future__ import annotations

import time
import urllib.parse
from typing import Any, Dict, List

from .. import diag, parsers_aux, util
from ..transport import TransportError
from .base import BROWSER_UA, Ctx, EndpointError, record_parse

NAME = "hot"
CAPABILITY = "hot"
NEEDS_TOR = False

NEWSNOW = "https://newsnow.busiyi.world/api/s"
MAX_COUNT = 100

#: Platform slug -> upstream source id.
#: The ids happen to equal the slugs today; the mapping is kept as data so
#: that an upstream rename is a one-line change instead of a code change.
PLATFORMS: Dict[str, str] = {
    "weibo": "weibo",
    "zhihu": "zhihu",
    "bilibili-hot-search": "bilibili-hot-search",
    "douyin": "douyin",
    "toutiao": "toutiao",
    "baidu": "baidu",
}

#: Human readable label for every platform slug.
PLATFORM_LABELS: Dict[str, str] = {
    "weibo": "微博热搜",
    "zhihu": "知乎热榜",
    "bilibili-hot-search": "B站热搜",
    "douyin": "抖音热点",
    "toutiao": "头条热榜",
    "baidu": "百度热搜",
}


def hot(ctx, platform, count=20) -> Dict[str, Any]:
    """Return the hot list of one Chinese platform.

    ``platform`` must be one of ``PLATFORMS``; anything else is refused
    before a URL is built.  The result is ``{"platform", "source", "items",
    "fetched_at", "label"}`` where each item carries ``title``, ``url`` and
    ``rank``.
    """
    slug = _clean_platform(platform)
    count = _clamp_count(count)
    upstream_id = PLATFORMS[slug]
    url = f"{NEWSNOW}?id={urllib.parse.quote(upstream_id, safe='')}"

    try:
        # The newsnow host answers 403 to a bot-shaped user agent and 200 to a
        # browser one (measured: same URL, only the UA differed).
        resp = ctx.transport.get(url, endpoint=NAME, timeout=ctx.slice(20), retries=2,
                                 headers={"User-Agent": BROWSER_UA,
                                          "Accept": "application/json"},
                                 cache_ttl=300, same_host_only=True)
    except TransportError as exc:
        raise EndpointError(exc.kind, exc.detail or "the newsnow request failed",
                            exc.status, NAME) from exc
    if not resp.ok:
        raise EndpointError(diag.classify_http(resp.status), f"HTTP {resp.status}",
                            resp.status, NAME)
    try:
        payload = resp.json()
    except (ValueError, AttributeError) as exc:
        record_parse(ctx, NAME, False)
        raise EndpointError(diag.UPSTREAM_CHANGED, f"payload was not JSON ({exc})",
                            resp.status, NAME) from exc

    items = parsers_aux.parse_newsnow(payload)
    record_parse(ctx, NAME, bool(items))
    if not items:
        raise EndpointError(diag.UPSTREAM_CHANGED,
                            "the upstream answered with no hot-list rows", resp.status, NAME)

    return {
        "platform": slug,
        "source": "newsnow",
        "items": items[:count],
        "fetched_at": util.iso_from_ts(int(time.time())),
        "label": PLATFORM_LABELS.get(slug, slug),
    }


# ------------------------------------------------------------------- helpers


def _clean_platform(platform: Any) -> str:
    """Refuse an unknown platform instead of guessing an upstream id."""
    slug = str(platform or "").strip().lower()
    if not slug or slug not in PLATFORMS:
        supported = ", ".join(sorted(PLATFORMS))
        raise EndpointError(diag.FAILED,
                            f"unknown platform {platform!r}; supported platforms: {supported}",
                            None, NAME)
    return slug


def _clamp_count(count: Any) -> int:
    try:
        value = int(count)
    except (TypeError, ValueError):
        value = 20
    return max(1, min(MAX_COUNT, value))


def probe(ctx) -> Dict[str, Any]:
    """Liveness check against the default board."""
    try:
        result = hot(ctx, "weibo", 3)
    except EndpointError as exc:
        return {"ok": False, "detail": exc.detail or exc.kind}
    except Exception as exc:  # noqa: BLE001 - a probe must never raise
        return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
    items = result.get("items") or []
    return {"ok": bool(items), "detail": f"{len(items)} rows" if items else "no rows"}
