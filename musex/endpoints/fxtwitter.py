"""fxtwitter v1: full post detail including view and bookmark counts.

Best source for engagement metrics and media.  Weaker than syndication for
structure: the reply parent is not always exposed and quoted posts come back
as a nested object rather than an id.

Known weakness: the upstream truncates large timeline responses mid-JSON, and
its search endpoint intermittently answers 503.
"""
from __future__ import annotations

from typing import Optional

from .. import diag, parsers
from ..model import Post
from ..transport import TransportError
from .base import Ctx, EndpointError, json_body, record_parse

NAME = "fxtwitter"
CAPABILITY = "read"
NEEDS_TOR = False

HOST = "https://api.fxtwitter.com"


def build_url(post_id: str, handle: Optional[str] = None) -> str:
    return f"{HOST}/{handle}/status/{post_id}" if handle else f"{HOST}/i/status/{post_id}"


def fetch(ctx: Ctx, post_id: str, handle: Optional[str] = None) -> Post:
    try:
        resp = ctx.transport.get(build_url(post_id, handle), endpoint=NAME,
                                 timeout=ctx.slice(12), retries=1, cache_ttl=300)
    except TransportError as exc:
        raise EndpointError(exc.kind, exc.detail or exc.kind, exc.status, NAME) from exc
    if not resp.ok:
        raise EndpointError(diag.classify_http(resp.status), f"HTTP {resp.status}",
                            resp.status, NAME)
    payload = json_body(resp, NAME)
    tweet = parsers.unwrap_fx(payload)
    if tweet is None:
        record_parse(ctx, NAME, False)
        raise EndpointError(diag.UPSTREAM_CHANGED, "no tweet object in payload", None, NAME)
    post = parsers.from_fx_tweet(tweet, NAME)
    if post is None:
        record_parse(ctx, NAME, False)
        raise EndpointError(diag.UPSTREAM_CHANGED, "tweet object had no id", None, NAME)
    record_parse(ctx, NAME, True)
    return post


def probe(ctx: Ctx) -> dict:
    try:
        resp = ctx.transport.get(f"{HOST}/i/status/20", endpoint=NAME,
                                 timeout=ctx.slice(10), retries=0)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
    if not resp.ok:
        return {"ok": False, "detail": f"HTTP {resp.status}"}
    try:
        tweet = parsers.unwrap_fx(resp.json())
    except ValueError:
        return {"ok": False, "detail": "payload was not JSON"}
    return {"ok": parsers.from_fx_tweet(tweet, NAME) is not None if tweet else False,
            "detail": "parsed" if tweet else "no tweet object"}
