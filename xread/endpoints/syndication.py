"""The syndication tweet-result endpoint.

Highest-fidelity source for a single post: it returns the structured payload
the embed widget uses, including the reply parent, the quoted post and the
article/note markers, without a login.

Known weaknesses:
  * unofficial and undocumented; X can retire it without notice
  * metrics are partial — no view or bookmark counts
  * note_tweet and Article bodies are truncated here and must be completed
    from the public status page
"""
from __future__ import annotations

import math
from typing import Optional

from .. import diag, parsers
from ..model import Post
from ..transport import TransportError
from .base import Ctx, EndpointError, json_body, raise_for, record_parse

NAME = "syndication"
CAPABILITY = "read"
NEEDS_TOR = False

HOST = "https://cdn.syndication.twimg.com"
PATH = "/tweet-result"
HEADERS = {"Accept": "application/json"}

_B36 = "0123456789abcdefghijklmnopqrstuvwxyz"


def _to_base36(value: float, precision: int = 20) -> str:
    """Render a float in base 36 the way JavaScript's Number#toString(36) does."""
    negative = value < 0
    value = abs(value)
    whole = int(value)
    frac = value - whole
    out = ""
    if whole == 0:
        out = "0"
    else:
        while whole:
            out = _B36[whole % 36] + out
            whole //= 36
    if frac > 0:
        out += "."
        for _ in range(precision):
            frac *= 36
            digit = int(frac)
            out += _B36[digit]
            frac -= digit
            if frac == 0:
                break
    return ("-" if negative else "") + out


def syndication_token(post_id: str) -> Optional[str]:
    """The community token formula: base36((id / 1e15) * pi) with 0 and . stripped.

    Unverified whether the endpoint still requires a computed token: the plain
    literal `0` is accepted today.  This is kept as a second candidate so that
    a tightened endpoint costs one extra request instead of a dead source.
    """
    try:
        number = int(post_id)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    value = (number / 1_000_000_000_000_000.0) * math.pi
    if value <= 0:
        return None
    return _to_base36(value).replace("0", "").replace(".", "") or None


def token_candidates(post_id: str):
    """Token values to try, cheapest first."""
    seen = []
    for token in ("0", syndication_token(post_id)):
        if token and token not in seen:
            seen.append(token)
    return seen


def fetch(ctx: Ctx, post_id: str, handle: Optional[str] = None) -> Post:
    last_detail = ""
    last_kind = diag.FAILED
    last_status = None
    for token in token_candidates(post_id):
        url = f"{HOST}{PATH}?id={post_id}&lang=en&token={token}"
        try:
            resp = ctx.transport.get(url, endpoint=NAME, timeout=ctx.slice(12),
                                     retries=1, headers=HEADERS, cache_ttl=300)
        except TransportError as exc:
            last_kind = exc.kind or diag.NETWORK
            last_detail = exc.detail or last_kind
            last_status = exc.status
            if last_kind == diag.BUDGET:
                break
            continue
        if not resp.ok:
            last_detail = f"HTTP {resp.status}"
            last_kind = diag.classify_http(resp.status)
            last_status = resp.status
            if resp.status in (404, 410):
                break
            continue
        payload = json_body(resp, NAME)
        if parsers.is_tombstone(payload):
            reason = parsers.tombstone_reason(payload) or "no reason given"
            raise EndpointError(diag.NOT_FOUND, f"post unavailable ({reason})", 404, NAME)
        post = parsers.from_syndication(payload, NAME)
        if post is not None:
            record_parse(ctx, NAME, True)
            return post
        record_parse(ctx, NAME, False)
        last_kind = diag.UPSTREAM_CHANGED
        last_detail = "payload had no usable post"

    raise EndpointError(last_kind, last_detail or "no response", last_status, NAME)


def probe(ctx: Ctx) -> dict:
    """Cheap liveness check against a long-lived public post."""
    try:
        resp = ctx.transport.get(f"{HOST}{PATH}?id=20&lang=en&token=0",
                                 endpoint=NAME, timeout=ctx.slice(10), retries=0,
                                 headers=HEADERS)
    except Exception as exc:  # noqa: BLE001 - probe must never raise
        return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
    if not resp.ok:
        return {"ok": False, "detail": f"HTTP {resp.status}"}
    try:
        payload = resp.json()
    except ValueError:
        return {"ok": False, "detail": "payload was not JSON"}
    post = parsers.from_syndication(payload, NAME)
    return {"ok": post is not None, "detail": "parsed" if post else "payload had no usable post"}
