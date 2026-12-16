"""A stdio MCP server so any MCP host can use xread as a tool.

It exposes the whole command surface, and routes every reply through the same
safety layer as the CLI, so a host that pipes tool output straight into a model
does not lose the untrusted-content boundary.

Transport: newline-delimited JSON-RPC 2.0 on stdin/stdout (the MCP stdio
transport).  No third-party dependency.

    python3 -m xread.mcp          # or: xread mcp
"""
from __future__ import annotations

import json
import sys
import traceback
from typing import Any, Callable, Dict, List, Optional

from . import __version__, safety
from .cli import wrap_fields
from .endpoints.base import Ctx, EndpointError
from .model import Post
from .read import ReadError
from .store import default_store
from .transport import Budget, Transport

PROTOCOL_VERSION = "2024-11-05"

_SHARED_TRANSPORT: Optional[Transport] = None


def _transport() -> Transport:
    """Reuse one persistent keep-alive connection pool across MCP tool calls."""
    global _SHARED_TRANSPORT
    if _SHARED_TRANSPORT is None:
        _SHARED_TRANSPORT = Transport(store=default_store(), budget=None)
    return _SHARED_TRANSPORT


def _ctx(budget: float = 90.0) -> Ctx:
    """Build a per-call Ctx backed by the persistent keep-alive Transport."""
    tr = _transport()
    return Ctx(transport=tr, budget=Budget(budget), store=tr.store, disabled=set())


def _posts_json(posts) -> List[dict]:
    out = []
    for p in posts:
        out.append(p.to_dict() if isinstance(p, Post) else p)
    return out


# ------------------------------------------------------------------ handlers


def tool_read(args: Dict[str, Any]) -> Dict[str, Any]:
    from . import read as read_mod
    from . import util

    handle, post_id = util.parse_ref(args.get("ref", ""))
    if not post_id:
        raise ValueError("ref is not an X status URL or a post id")
    ctx = _ctx(float(args.get("budget") or 60))
    fast = bool(args.get("fast"))
    post = read_mod.fetch_post(ctx, post_id, handle, merge=not fast, fast=fast)
    if not args.get("no_complete"):
        read_mod.complete_post(ctx, post)
    return {"post": post.to_dict()}


def tool_thread(args: Dict[str, Any]) -> Dict[str, Any]:
    from . import graph, util

    handle, post_id = util.parse_ref(args.get("ref", ""))
    if not post_id:
        raise ValueError("ref is not an X status URL or a post id")
    ctx = _ctx(float(args.get("budget") or 120))
    return graph.build_thread(ctx, post_id, handle,
                              max_posts=int(args.get("max_posts") or 200)).to_dict()


def tool_replies(args: Dict[str, Any]) -> Dict[str, Any]:
    from . import graph, util

    handle, post_id = util.parse_ref(args.get("ref", ""))
    if not post_id:
        raise ValueError("ref is not an X status URL or a post id")
    ctx = _ctx(float(args.get("budget") or 90))
    return graph.build_replies(ctx, post_id, handle, count=int(args.get("count") or 30),
                               pages=int(args.get("pages") or 3))


def tool_timeline(args: Dict[str, Any]) -> Dict[str, Any]:
    from .endpoints import profile

    ctx = _ctx(float(args.get("budget") or 90))
    result = profile.timeline(ctx, args.get("handle", ""), count=int(args.get("count") or 20),
                              include_replies=bool(args.get("include_replies")))
    result["posts"] = _posts_json(result.get("posts", []))
    return result


def tool_search(args: Dict[str, Any]) -> Dict[str, Any]:
    from . import search

    query = str(args.get("query") or "").strip()
    if not query:
        raise ValueError("query is empty")
    ctx = _ctx(float(args.get("budget") or 90))
    return search.search(ctx, query, int(args.get("count") or 20),
                         leg_budget=float(args.get("leg_budget") or 25),
                         explain=bool(args.get("explain")),
                         sort=str(args.get("sort") or "balanced"),
                         enrich=bool(args.get("enrich")))


def tool_trends(args: Dict[str, Any]) -> Dict[str, Any]:
    from .endpoints import trends

    ctx = _ctx(45)
    return trends.trends(ctx, args.get("region"), int(args.get("count") or 20))


def tool_hot(args: Dict[str, Any]) -> Dict[str, Any]:
    from .endpoints import hot

    ctx = _ctx(45)
    return hot.hot(ctx, args.get("platform") or "weibo", int(args.get("count") or 20))


def tool_profile(args: Dict[str, Any]) -> Dict[str, Any]:
    from .endpoints import profile

    ctx = _ctx(45)
    return profile.profile(ctx, args.get("handle", ""))


def tool_followers(args: Dict[str, Any]) -> Dict[str, Any]:
    from .endpoints import profile

    ctx = _ctx(float(args.get("budget") or 60))
    return profile.followers(ctx, args.get("handle", ""),
                             count=int(args.get("count") or 50),
                             cursor=args.get("cursor"))


def tool_following(args: Dict[str, Any]) -> Dict[str, Any]:
    from .endpoints import profile

    ctx = _ctx(float(args.get("budget") or 60))
    return profile.following(ctx, args.get("handle", ""),
                             count=int(args.get("count") or 50),
                             cursor=args.get("cursor"))


def tool_search_users(args: Dict[str, Any]) -> Dict[str, Any]:
    from .endpoints import profile

    query = str(args.get("query") or "").strip()
    if not query:
        raise ValueError("query is empty")
    ctx = _ctx(float(args.get("budget") or 60))
    return profile.search_users(ctx, query, count=int(args.get("count") or 20))


def tool_status(args: Dict[str, Any]) -> Dict[str, Any]:
    from concurrent.futures import ThreadPoolExecutor
    import time
    from .cli import all_endpoints
    from .transport import tor_address, tor_reachable

    ctx = _ctx(float(args.get("budget") or 60))
    started = time.time()

    fx_shared = {"fxembed": 0, "fxtwitter": 1, "profile": 2, "trends": 3}

    def probe(module):
        slot = fx_shared.get(module.NAME)
        if slot:
            time.sleep(0.15 * slot)
        t0 = time.time()
        try:
            out = module.probe(ctx)
        except Exception as exc:  # noqa: BLE001
            out = {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
        out["latency_ms"] = int((time.time() - t0) * 1000)
        out["endpoint"] = module.NAME
        out["capability"] = module.CAPABILITY
        out["needs_tor"] = bool(getattr(module, "NEEDS_TOR", False))
        out["health"] = ctx.store.health(module.NAME)
        return out

    with ThreadPoolExecutor(max_workers=10) as pool:
        rows = list(pool.map(probe, all_endpoints()))
    addr = tor_address()
    return {
        "version": __version__,
        "tor": {"configured": addr is not None,
                "reachable": tor_reachable() if addr is not None else False,
                "address": f"{addr[0]}:{addr[1]}" if addr is not None else None},
        "endpoints": rows,
        "elapsed_ms": int((time.time() - started) * 1000),
    }


def tool_grok(args: Dict[str, Any]) -> Dict[str, Any]:
    from . import grok

    ctx = _ctx(float(args.get("budget") or 120))
    result = grok.ask(ctx, str(args.get("prompt") or ""),
                      limit_posts=int(args.get("posts") or 0),
                      model=args.get("model"))
    result["posts"] = _posts_json(result.get("posts", []))
    return result


def tool_media(args: Dict[str, Any]) -> Dict[str, Any]:
    from . import read as read_mod
    from . import media, util

    handle, post_id = util.parse_ref(args.get("ref", ""))
    if not post_id:
        raise ValueError("ref is not an X status URL or a post id")
    ctx = _ctx(90)
    post = read_mod.fetch_post(ctx, post_id, handle)
    return media.download(ctx, post, args.get("outdir") or media.DEFAULT_DIR)


TOOLS = [
    {
        "name": "xread_read",
        "description": "Read one X post in full: text (note_tweet and X Article "
                       "reconstructed), author, metrics, media, parents and quotes.",
        "handler": tool_read,
        "inputSchema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string", "description": "x.com status URL or numeric post id"},
                "fast": {"type": "boolean", "description": "return on the fastest primary source without waiting to merge"},
                "no_complete": {"type": "boolean", "description": "skip long-form completion"},
            },
            "required": ["ref"],
        },
    },
    {
        "name": "xread_thread",
        "description": "Rebuild the author's self-reply thread around a post, plus the "
                       "start path up to the root and other authors' replies.",
        "handler": tool_thread,
        "inputSchema": {
            "type": "object",
            "properties": {"ref": {"type": "string"}, "max_posts": {"type": "integer"}},
            "required": ["ref"],
        },
    },
    {
        "name": "xread_replies",
        "description": "Page through a post's reply section. The count is always a floor: "
                       "replies behind a login are not reachable.",
        "handler": tool_replies,
        "inputSchema": {
            "type": "object",
            "properties": {"ref": {"type": "string"}, "count": {"type": "integer"},
                           "pages": {"type": "integer"}},
            "required": ["ref"],
        },
    },
    {
        "name": "xread_timeline",
        "description": "An account's recent posts, with truncation detection and salvage.",
        "handler": tool_timeline,
        "inputSchema": {
            "type": "object",
            "properties": {"handle": {"type": "string"}, "count": {"type": "integer"},
                           "include_replies": {"type": "boolean"}},
            "required": ["handle"],
        },
    },
    {
        "name": "xread_search",
        "description": "Search X by keyword across independent search legs, fused by "
                       "reciprocal rank and ranked by an explicit score.",
        "handler": tool_search,
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}, "count": {"type": "integer"},
                           "leg_budget": {"type": "number"},
                           "sort": {"type": "string", "enum": ["balanced", "top", "latest"]},
                           "enrich": {"type": "boolean"},
                           "explain": {"type": "boolean"}},
            "required": ["query"],
        },
    },
    {
        "name": "xread_trends",
        "description": "X trending topics, with the change against the previous snapshot.",
        "handler": tool_trends,
        "inputSchema": {
            "type": "object",
            "properties": {"region": {"type": "string"}, "count": {"type": "integer"}},
        },
    },
    {
        "name": "xread_hot",
        "description": "Chinese platform hot lists: weibo, zhihu, bilibili-hot-search, "
                       "douyin, toutiao, baidu.",
        "handler": tool_hot,
        "inputSchema": {
            "type": "object",
            "properties": {"platform": {"type": "string"}, "count": {"type": "integer"}},
        },
    },
    {
        "name": "xread_profile",
        "description": "One account's profile.",
        "handler": tool_profile,
        "inputSchema": {"type": "object", "properties": {"handle": {"type": "string"}},
                        "required": ["handle"]},
    },
    {
        "name": "xread_followers",
        "description": "List an account's followers with cursor pagination.",
        "handler": tool_followers,
        "inputSchema": {
            "type": "object",
            "properties": {"handle": {"type": "string"}, "count": {"type": "integer"},
                           "cursor": {"type": "string"}},
            "required": ["handle"],
        },
    },
    {
        "name": "xread_following",
        "description": "List accounts an account follows with cursor pagination.",
        "handler": tool_following,
        "inputSchema": {
            "type": "object",
            "properties": {"handle": {"type": "string"}, "count": {"type": "integer"},
                           "cursor": {"type": "string"}},
            "required": ["handle"],
        },
    },
    {
        "name": "xread_search_users",
        "description": "Search X accounts by name or handle (FxEmbed with Nitter fallback).",
        "handler": tool_search_users,
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}, "count": {"type": "integer"}},
            "required": ["query"],
        },
    },
    {
        "name": "xread_grok",
        "description": "Ask Grok about X (needs the operator's xAI key or their own Grok "
                       "session cookie) and optionally fetch the posts it cites.",
        "handler": tool_grok,
        "inputSchema": {
            "type": "object",
            "properties": {"prompt": {"type": "string"}, "posts": {"type": "integer"},
                           "model": {"type": "string"}},
            "required": ["prompt"],
        },
    },
    {
        "name": "xread_media",
        "description": "Download a post's media to local disk and return a manifest.",
        "handler": tool_media,
        "inputSchema": {
            "type": "object",
            "properties": {"ref": {"type": "string"}, "outdir": {"type": "string"}},
            "required": ["ref"],
        },
    },
    {
        "name": "xread_status",
        "description": "Probe every endpoint and return the channel health matrix.",
        "handler": tool_status,
        "inputSchema": {"type": "object", "properties": {}},
    },
]

BY_NAME = {t["name"]: t for t in TOOLS}


# ------------------------------------------------------------------ protocol


def _ok(id_, result):
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def _err(id_, code: int, message: str, data: Any = None):
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": id_, "error": error}


def handle(request: Dict[str, Any]) -> Dict[str, Any]:
    """Handle one JSON-RPC request.  Pure enough to unit test."""
    method = request.get("method")
    id_ = request.get("id")
    params = request.get("params") or {}

    if method == "initialize":
        return _ok(id_, {
            "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "xread", "version": __version__},
        })
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return _ok(id_, {})
    if method == "tools/list":
        return _ok(id_, {"tools": [
            {k: t[k] for k in ("name", "description", "inputSchema")} for t in TOOLS
        ]})
    if method == "tools/call":
        name = params.get("name")
        tool = BY_NAME.get(name)
        if not tool:
            return _err(id_, -32602, f"unknown tool {name!r}")
        args = params.get("arguments") or {}
        try:
            payload = tool["handler"](args if isinstance(args, dict) else {})
        except ReadError as exc:
            return _ok(id_, {
                "content": [{"type": "text",
                             "text": json.dumps({"error": exc.envelope.to_dict()},
                                                ensure_ascii=False, indent=2)}],
                "isError": True,
            })
        except EndpointError as exc:
            return _ok(id_, {
                "content": [{"type": "text", "text": f"xread error ({exc.kind}): {exc.detail}"}],
                "isError": True,
            })
        except (ValueError, KeyError) as exc:
            return _ok(id_, {
                "content": [{"type": "text", "text": f"invalid arguments: {exc}"}],
                "isError": True,
            })
        except Exception as exc:  # noqa: BLE001 - a tool must answer, not traceback
            return _ok(id_, {
                "content": [{"type": "text", "text": f"internal error: {type(exc).__name__}"}],
                "isError": True,
            })
        safe = wrap_fields(payload)
        if isinstance(safe, dict):
            safe["_notice"] = safety.agent_notice()
        text = json.dumps(safe, ensure_ascii=False, indent=2)
        return _ok(id_, {"content": [{"type": "text", "text": text}]})

    return _err(id_, -32601, f"method not found: {method}")


def serve(stdin=None, stdout=None) -> int:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    try:
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                request = json.loads(line)
            except ValueError:
                stdout.write(json.dumps(_err(None, -32700, "parse error")) + "\n")
                stdout.flush()
                continue
            if not isinstance(request, dict):
                stdout.write(json.dumps(_err(None, -32600, "invalid request")) + "\n")
                stdout.flush()
                continue
            try:
                response = handle(request)
            except Exception:  # noqa: BLE001 - never die on one bad request
                response = _err(request.get("id"), -32603,
                                "internal error", traceback.format_exc(limit=1))
            if response is not None:
                stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
                stdout.flush()
    except (BrokenPipeError, KeyboardInterrupt):
        return 0
    return 0


def main(argv=None) -> int:
    return serve()


if __name__ == "__main__":
    raise SystemExit(main())
