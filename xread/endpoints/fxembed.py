"""FxEmbed v2: status, conversation and thread endpoints.

The browsing surface: cursor-paginated conversation, thread expansion and
profile timelines.  This is the only source that actually pages through a
reply section.

Known weaknesses:
  * profile statuses require `with_replies=1` or the upstream answers 404
  * large-account responses are cut mid-JSON; the caller must salvage
  * /2/trends answers HTTP 200 with an empty list
  * /2/search intermittently answers 503 "API limitations"
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from .. import diag, parsers
from ..model import Post
from ..transport import TransportError
from .base import Ctx, EndpointError, json_body, record_parse

NAME = "fxembed"
CAPABILITY = "read"
NEEDS_TOR = False

V2 = "https://api.fxtwitter.com/2"


def fetch(ctx: Ctx, post_id: str, handle: Optional[str] = None) -> Post:
    try:
        resp = ctx.transport.get(f"{V2}/status/{post_id}", endpoint=NAME,
                                 timeout=ctx.slice(12), retries=1, cache_ttl=300)
    except TransportError as exc:
        raise EndpointError(exc.kind, exc.detail or exc.kind, exc.status, NAME) from exc
    if not resp.ok:
        raise EndpointError(diag.classify_http(resp.status), f"HTTP {resp.status}",
                            resp.status, NAME)
    payload = json_body(resp, NAME)
    candidate = payload.get("status") if isinstance(payload, dict) else None
    post = parsers.from_fx2_status(candidate or payload, NAME)
    if post is None:
        record_parse(ctx, NAME, False)
        raise EndpointError(diag.UPSTREAM_CHANGED, "payload had no usable status", None, NAME)
    record_parse(ctx, NAME, True)
    return post


def thread(ctx: Ctx, post_id: str) -> List[Post]:
    try:
        resp = ctx.transport.get(f"{V2}/thread/{post_id}", endpoint=NAME,
                                 timeout=ctx.slice(15), retries=1, cache_ttl=300)
    except TransportError as exc:
        raise EndpointError(exc.kind, exc.detail or exc.kind, exc.status, NAME) from exc
    if not resp.ok:
        raise EndpointError(diag.classify_http(resp.status), f"HTTP {resp.status}",
                            resp.status, NAME)
    payload = json_body(resp, NAME)
    posts = parsers.from_fx2_list(payload, "thread", NAME)
    record_parse(ctx, NAME, bool(posts))
    return posts


def conversation(ctx: Ctx, post_id: str, count: int = 20, cursor: Optional[str] = None) -> Dict[str, Any]:
    """One page of the reply section."""
    import urllib.parse

    params = {"count": str(max(1, min(50, count)))}
    if cursor:
        params["cursor"] = cursor
    url = f"{V2}/conversation/{post_id}?{urllib.parse.urlencode(params)}"
    try:
        resp = ctx.transport.get(url, endpoint=NAME, timeout=ctx.slice(20), retries=1,
                                 cache_ttl=120)
    except TransportError as exc:
        raise EndpointError(exc.kind, exc.detail or exc.kind, exc.status, NAME) from exc
    if not resp.ok:
        raise EndpointError(diag.classify_http(resp.status), f"HTTP {resp.status}",
                            resp.status, NAME)
    payload = json_body(resp, NAME)
    out = parsers.from_fx2_conversation(payload, NAME)
    record_parse(ctx, NAME, bool(out["replies"] or out["root"]))
    return out


def probe(ctx: Ctx) -> dict:
    try:
        resp = ctx.transport.get(f"{V2}/status/20", endpoint=NAME,
                                 timeout=ctx.slice(10), retries=0)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
    if not resp.ok:
        return {"ok": False, "detail": f"HTTP {resp.status}"}
    try:
        payload = resp.json()
    except ValueError:
        return {"ok": False, "detail": "payload was not JSON"}
    candidate = payload.get("status") if isinstance(payload, dict) else None
    return {"ok": parsers.from_fx2_status(candidate or payload, NAME) is not None,
            "detail": "parsed"}
