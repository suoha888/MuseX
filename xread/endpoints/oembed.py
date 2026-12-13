"""publish.twitter.com oembed.

The weakest read source: rendered text and author only, no metrics, no parent,
no thread.  It earns its place as the last link of the read chain because it
is a different origin with a different failure mode — when the mirrors are all
refusing, oembed frequently still answers.

Weakness: the endpoint is an official embed widget, not a data API; it may
eventually require a token or rate-limit harder.
"""
from __future__ import annotations

from typing import Optional

from .. import diag, parsers, util
from ..model import Post
from ..transport import TransportError
from .base import Ctx, EndpointError, json_body, record_parse

NAME = "oembed"
CAPABILITY = "read"
NEEDS_TOR = False

HOST = "https://publish.twitter.com/oembed"
# the endpoint moved to publish.x.com and still answers there by redirect;
# this is the one documented host change we accept rather than reject
EXTRA_REDIRECT_HOSTS = ("publish.x.com",)


def fetch(ctx: Ctx, post_id: str, handle: Optional[str] = None) -> Post:
    target = util.status_url(handle, post_id)
    import urllib.parse

    url = f"{HOST}?{urllib.parse.urlencode({'url': target, 'omit_script': '1'})}"
    try:
        resp = ctx.transport.get(url, endpoint=NAME, timeout=ctx.slice(12),
                                 retries=1, cache_ttl=600,
                                 extra_redirect_hosts=EXTRA_REDIRECT_HOSTS)
    except TransportError as exc:
        raise EndpointError(exc.kind, exc.detail or exc.kind, exc.status, NAME) from exc
    if not resp.ok:
        raise EndpointError(diag.classify_http(resp.status), f"HTTP {resp.status}",
                            resp.status, NAME)
    payload = json_body(resp, NAME)
    post = parsers.from_oembed(payload, post_id, NAME)
    if post is None:
        record_parse(ctx, NAME, False)
        raise EndpointError(diag.UPSTREAM_CHANGED, "oembed payload had no text", None, NAME)
    record_parse(ctx, NAME, True)
    return post


def probe(ctx: Ctx) -> dict:
    import urllib.parse

    target = util.status_url("jack", "20")
    url = f"{HOST}?{urllib.parse.urlencode({'url': target, 'omit_script': '1'})}"
    try:
        resp = ctx.transport.get(url, endpoint=NAME, timeout=ctx.slice(10),
                                 retries=0, extra_redirect_hosts=EXTRA_REDIRECT_HOSTS)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
    if not resp.ok:
        return {"ok": False, "detail": f"HTTP {resp.status}"}
    try:
        payload = resp.json()
    except ValueError:
        return {"ok": False, "detail": "payload was not JSON"}
    ok = parsers.from_oembed(payload, "20", NAME) is not None
    return {"ok": ok, "detail": "parsed" if ok else "payload had no usable text"}
