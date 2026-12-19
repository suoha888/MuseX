"""vxtwitter: an independent mirror, used when fxtwitter is the problem.

Weakness: same truncation behaviour as fxtwitter and no advantage over it, so
it sits behind fxtwitter in the read chain rather than beside it.
"""
from __future__ import annotations

from typing import Optional

from .. import diag, parsers
from ..model import Post
from ..transport import TransportError
from .base import Ctx, EndpointError, json_body, record_parse

NAME = "vxtwitter"
CAPABILITY = "read"
NEEDS_TOR = False

HOST = "https://api.vxtwitter.com"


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
    post = parsers.from_vx_flat(payload, NAME)
    if post is None:
        record_parse(ctx, NAME, False)
        raise EndpointError(diag.UPSTREAM_CHANGED, "payload had no usable post", None, NAME)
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
        post = parsers.from_vx_flat(resp.json(), NAME)
    except ValueError:
        return {"ok": False, "detail": "payload was not JSON"}
    return {"ok": post is not None,
            "detail": "parsed" if post else "flat payload had no usable id"}
