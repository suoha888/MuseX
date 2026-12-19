"""Command-line interface.

Every command returns a structured dict; the text mode is a rendering of that
same dict, never a separate code path.  Both modes pass fetched text through
`xread.safety` before it leaves the process.

Usage:
    python3 -m xread <command> [args] [--json] [--raw]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from typing import Any, Dict, List, Optional

from . import __version__, diag, safety, util
from .endpoints.base import Ctx, EndpointError
from .model import Post
from .store import default_store
from .transport import Budget, Transport


def all_endpoints():
    """Import every endpoint module lazily (used only by `status`)."""
    from . import grok, media
    from .endpoints import (ddg, exa, fxembed, fxtwitter, hot, nitter, oembed,
                            page, profile, searxng, startpage, syndication,
                            tavily, trends, vxtwitter, you)

    return (syndication, fxembed, fxtwitter, vxtwitter, oembed, page,
            nitter, searxng, ddg, startpage, tavily, you, exa,
            trends, hot, profile, grok, media)

# Long-form free text: wrapped in an untrusted envelope.
WRAP_FIELDS = ("text", "description", "bio", "context", "answer", "detail", "error", "message")
# Short identifier-like fields: defanged but not wrapped.  A trend name or a
# hot-list title is a token the caller wants to reuse as a search key, and an
# envelope around it would add newlines and break single-line rendering.
# neutralize() still removes the wrapper tags, the nonce and marker
# impersonation, so an account name cannot smuggle framing either.
NEUTRALIZE_FIELDS = ("name", "title", "article_title", "author_name", "location")


# ------------------------------------------------------------------ plumbing


_SHARED_TRANSPORT: Optional[Transport] = None
_SHARED_TRANSPORT_LOCK = threading.Lock()


def build_ctx(args) -> Ctx:
    global _SHARED_TRANSPORT
    store = default_store()
    raw_budget = getattr(args, "budget", None)
    budget = Budget(raw_budget)
    if raw_budget is None:
        with _SHARED_TRANSPORT_LOCK:
            if _SHARED_TRANSPORT is None or _SHARED_TRANSPORT.store is not store:
                _SHARED_TRANSPORT = Transport(store=store, budget=None)
            transport = _SHARED_TRANSPORT
    else:
        transport = Transport(store=store, budget=budget)
    disabled = set()
    for name in (getattr(args, "no_leg", None) or []):
        disabled.add(name)
    for name in (getattr(args, "no_source", None) or []):
        disabled.add(name)
    return Ctx(transport=transport, budget=budget, store=store, disabled=disabled)


def wrap_fields(obj: Any) -> Any:
    """Wrap long-form text and defang short fields throughout a result tree."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in ("sources", "_notice"):
                # field provenance: endpoint names, not X-authored content
                out[k] = v
            elif k in WRAP_FIELDS and isinstance(v, str) and v:
                out[k] = safety.wrap_untrusted(v, "x")
            elif k in NEUTRALIZE_FIELDS and isinstance(v, str) and v:
                out[k] = safety.neutralize(v)
            else:
                out[k] = wrap_fields(v)
        return out
    if isinstance(obj, list):
        return [wrap_fields(i) for i in obj]
    return safety.neutralize(obj) if isinstance(obj, str) else obj


# Marks a rendered line as program-authored rather than fetched from X.
# The safety layer quotes any line that looks like one of our own markers, so
# mixing our headers into the same blob as post text would deface our own
# output.  Segments are split on this marker and only the untrusted ones get
# wrapped.
PROSE = "\x00"


def emit(result: Dict[str, Any], args, renderer=None):
    if args.json:
        payload = result if getattr(args, "raw", False) else wrap_fields(result)
        if not getattr(args, "raw", False):
            payload["_notice"] = safety.agent_notice()
        json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
        return

    text = renderer(result) if renderer else json.dumps(result, ensure_ascii=False, indent=2)
    if getattr(args, "raw", False):
        sys.stdout.write(text.replace(PROSE, "") + "\n")
        return

    notice_written = False
    for is_prose, lines in _segments(text):
        block = "\n".join(lines)
        if not block.strip():
            continue
        if is_prose:
            sys.stdout.write(block + "\n")
        else:
            if not notice_written:
                sys.stdout.write(safety.agent_notice() + "\n\n")
                notice_written = True
            sys.stdout.write(safety.wrap_untrusted(block, "xread") + "\n")


def _segments(text: str):
    """Split rendered text into alternating program-authored / untrusted runs."""
    segs = []
    for line in text.splitlines():
        is_prose = line.startswith(PROSE)
        clean = line[1:] if is_prose else line
        if segs and segs[-1][0] == is_prose:
            segs[-1][1].append(clean)
        else:
            segs.append((is_prose, [clean]))
    return segs


def fail(envelope: diag.Diag, args):
    if args.json:
        json.dump(wrap_fields({"error": envelope.to_dict(), "_notice": safety.agent_notice()}), sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
    else:
        sys.stdout.write(f"[xread] {envelope.kind}")
        if envelope.endpoint:
            sys.stdout.write(f" endpoint={envelope.endpoint}")
        sys.stdout.write("\n")
        for note in envelope.notes:
            sys.stdout.write(safety.wrap_untrusted(str(note), "diagnostic") + "\n")
        for cause in envelope.likely_causes:
            sys.stdout.write(f"  likely: {cause}\n")
        for action in envelope.next_actions:
            sys.stdout.write(f"  next: {action}\n")
        for attempt in envelope.attempts:
            sys.stdout.write(f"  attempt: {json.dumps(attempt.to_dict(), ensure_ascii=False)}\n")
    return 1


def header(command: str, **fields) -> str:
    bits = " ".join(f"{k}={safety.neutralize(str(v)).replace(chr(10), chr(32)).replace(chr(13), chr(32))}" for k, v in fields.items() if v not in (None, ""))
    return PROSE + f"[xread] {command}" + (f" {bits}" if bits else "")


def section(title: str) -> str:
    return PROSE + safety.neutralize(str(title)).replace("\n", " ").replace("\r", " ")


# ------------------------------------------------------------------ renderers


def render_post(post: dict, index: Optional[int] = None) -> str:
    head = f"@{post.get('author') or '?'} ({post.get('id')})"
    if post.get("reposted_by"):
        head += f" [reposted by @{post['reposted_by']}]"
    if index is not None:
        head = f"{index}. {head}"
    bits = []
    for key in ("likes", "reposts", "replies", "views", "bookmarks"):
        if post.get(key) is not None:
            bits.append(f"{key}={post[key]}")
    if post.get("created_at"):
        bits.append(str(post["created_at"])[:19])
    line = head + (("  [" + ", ".join(bits) + "]") if bits else "")
    body = safety.neutralize(str(post.get("text") or "")).strip()
    if post.get("url"):
        line += f"\n    {safety.neutralize(str(post['url']))}"
    if body:
        line += f"\n    {body}"
    return line


def render_posts(posts: List[dict], numbered: bool = True) -> str:
    if not posts:
        return "(no posts)"
    out = []
    for i, post in enumerate(posts, start=1):
        out.append(render_post(post, i if numbered else None))
        out.append("")
    return "\n".join(out).rstrip()


def render_notes(notes: List[str]) -> str:
    if not notes:
        return ""
    return "\n".join(safety.wrap_untrusted(str(n), "diagnostic") for n in notes)


# ------------------------------------------------------------------ commands


def cmd_read(args) -> int:
    from . import read

    handle, post_id = util.parse_ref(args.ref)
    if not post_id:
        return fail(diag.failure("read", diag.NOT_FOUND, f"could not parse a post id from {args.ref!r}",
                                 ["the input is not a status URL, a mirror URL or a bare id"],
                                 ["pass an x.com status URL or a numeric post id"]), args)
    ctx = build_ctx(args)
    d = diag.Diag(endpoint="read")
    fast = bool(getattr(args, "fast", False))
    try:
        post = read.fetch_post(ctx, post_id, handle, merge=not fast, fast=fast,
                               prefetch_page=not args.no_complete, d=d)
    except read.ReadError as exc:
        return fail(exc.envelope, args)
    if not args.no_complete:
        read.complete_post(ctx, post, d=d)
    result = {"post": post.to_dict(), "diagnostics": d.to_dict()}

    def renderer(r):
        parts = [header("read", id=post.id, author=post.author,
                        sources=",".join(sorted(set(post.sources.values()))) or "-"),
                 render_post(r["post"])]
        if r["diagnostics"].get("notes"):
            parts.append(render_notes(r["diagnostics"]["notes"]))
        return "\n".join(p for p in parts if p)

    emit(result, args, renderer)
    return 0


def cmd_thread(args) -> int:
    from . import graph, read

    handle, post_id = util.parse_ref(args.ref)
    if not post_id:
        return fail(diag.failure("thread", diag.NOT_FOUND, f"could not parse a post id from {args.ref!r}",
                                 ["the input is not a status URL or a bare id"],
                                 ["pass an x.com status URL or a numeric post id"]), args)
    ctx = build_ctx(args)
    try:
        result = graph.build_thread(ctx, post_id, handle, max_posts=args.max_posts,
                                    max_hops=args.max_hops, concurrency=args.concurrency,
                                    complete=not args.no_complete, replies=not args.no_replies,
                                    budget_s=args.budget or 90.0)
    except read.ReadError as exc:
        return fail(exc.envelope, args)

    payload = result.to_dict()

    def renderer(r):
        parts = [header("thread", id=post_id, posts=len(r["posts"]), hops=r["hops"],
                        coverage=r["coverage"])]
        parts.append(section("--- thread ---"))
        parts.append(render_posts(r["posts"]))
        if r["ancestors"]:
            parts.append(section("--- start path by other authors ---"))
            parts.append(render_posts(r["ancestors"]))
        if r["quoted"]:
            parts.append(section("--- quoted ---"))
            parts.append(render_posts(r["quoted"]))
        if r["replies"]:
            parts.append(section(f"--- replies by others ({len(r['replies'])}, a floor) ---"))
            parts.append(render_posts(r["replies"]))
        if r["failed_ids"]:
            parts.append(PROSE + f"[xread] failed_ids: {', '.join(r['failed_ids'])}")
        parts.append(PROSE + f"[xread] excluded_by_design: {r['excluded_by_design']}")
        parts.append(render_notes(r["notes"]))
        return "\n".join(p for p in parts if p)

    emit(payload, args, renderer)
    return 0


def cmd_replies(args) -> int:
    from . import graph

    handle, post_id = util.parse_ref(args.ref)
    if not post_id:
        return fail(diag.failure("replies", diag.NOT_FOUND, f"could not parse a post id from {args.ref!r}",
                                 ["the input is not a status URL or a bare id"],
                                 ["pass an x.com status URL or a numeric post id"]), args)
    ctx = build_ctx(args)
    result = graph.build_replies(ctx, post_id, handle, count=args.count,
                                 pages=args.pages, concurrency=args.concurrency,
                                 budget_s=args.budget or 60.0)

    def renderer(r):
        parts = [header("replies", id=post_id, count=r["count"], coverage=r["coverage"])]
        if r.get("root"):
            parts.append(section("--- root ---"))
            parts.append(render_post(r["root"]))
        parts.append(section(f"--- replies ({r['count']}) ---"))
        parts.append(render_posts(r["replies"]))
        parts.append(render_notes(r["diagnostics"].get("notes", [])))
        return "\n".join(p for p in parts if p)

    emit(result, args, renderer)
    return 0


def cmd_timeline(args) -> int:
    from .endpoints import profile

    ctx = build_ctx(args)
    handle = util.clean_handle(args.handle)
    if not handle:
        return fail(diag.failure("timeline", diag.NOT_FOUND, f"not a valid handle: {args.handle!r}",
                                 ["handles are 1-15 characters of letters, digits and underscore"],
                                 ["pass the handle without the @"]), args)
    try:
        result = profile.timeline(ctx, handle, count=args.count,
                                  include_replies=args.include_replies,
                                  cursor=args.cursor, pages=args.pages)
    except EndpointError as exc:
        return fail(_envelope(exc, "timeline"), args)

    payload = dict(result)
    payload["posts"] = [p.to_dict() if isinstance(p, Post) else p for p in result.get("posts", [])]

    def renderer(r):
        parts = [header("timeline", handle=handle, count=len(r["posts"]),
                        coverage=r.get("coverage"), cursor=r.get("cursor") or "-")]
        parts.append(render_posts(r["posts"]))
        parts.append(render_notes(r.get("notes", [])))
        return "\n".join(p for p in parts if p)

    emit(payload, args, renderer)
    return 0


def cmd_search(args) -> int:
    from . import search

    ctx = build_ctx(args)
    legs = [l for l in search.LEGS if l.NAME not in (args.no_leg or [])]
    from .filters import SearchFilters, FILTER_KEYS
    try:
        filters = SearchFilters(**{k: getattr(args, k) for k in FILTER_KEYS})
        result = search.search(ctx, args.query, args.count, legs=legs,
                               leg_budget=args.leg_budget, explain=args.explain,
                               sort=args.sort, enrich=args.enrich, mode=args.mode,
                               filters=filters, fresh=args.fresh)
    except ValueError as exc:
        return fail(diag.failure("search", "invalid_arguments", observed=str(exc)), args)

    def renderer(r):
        parts = [header("search", q=safety.neutralize(r["query"]).replace("\n", " "), sort=r.get("sort"), mode=r.get("mode"), count=r["count"],
                        legs=f"{sum(1 for l in r['legs'] if l['returned'])}/{len(r['legs'])}",
                        elapsed_ms=r["elapsed_ms"], coverage=r["coverage"])]
        parts.append(render_posts(r["posts"]))
        parts.append(section("--- legs ---"))
        for leg in r["legs"]:
            parts.append(PROSE + f"  {leg['name']:<12} returned={leg['returned']:<4} "
                                 f"unique={leg.get('unique', 0):<4} {leg['kind']:<14} "
                                 f"{leg['latency_ms']}ms")
            if leg.get("detail"):
                parts.append(safety.wrap_untrusted(leg["detail"], "upstream"))
        parts.append(render_notes(r["diagnostics"].get("notes", [])))
        if r["filter_rejections"]:
            parts.append(section("Filter rejections: " + json.dumps(r["filter_rejections"])))
        if r["outcome"] == "upstream_failure":
            parts.append(section("Search unavailable: inspect the leg failures above."))
        return "\n".join(p for p in parts if p)

    emit(result, args, renderer)
    return 1 if result["outcome"] == "upstream_failure" else 0


def cmd_trends(args) -> int:
    from .endpoints import trends

    ctx = build_ctx(args)
    try:
        result = trends.trends(ctx, args.region, args.count)
    except EndpointError as exc:
        return fail(_envelope(exc, "trends"), args)

    def renderer(r):
        parts = [header("trends", region=r.get("region") or "worldwide",
                        source=r.get("source"), count=len(r.get("items", [])))]
        for row in r.get("items", []):
            vol = row.get("volume_text") or row.get("volume") or ""
            change = row.get("change") or ""
            parts.append(f"  {row.get('rank', '-'):>3}. {row.get('name')}  {vol} {change}".rstrip())
        delta = r.get("delta") or {}
        if delta.get("new"):
            parts.append(PROSE + "  NEW: " + ", ".join(str(i.get("name")) for i in delta["new"]))
        if delta.get("dropped_names"):
            parts.append(PROSE + "  dropped: " + ", ".join(str(n) for n in delta["dropped_names"]))
        parts.append(render_notes(r.get("notes", [])))
        return "\n".join(p for p in parts if p)

    emit(result, args, renderer)
    return 0


def cmd_hot(args) -> int:
    from concurrent.futures import ThreadPoolExecutor
    from .endpoints import hot

    ctx = build_ctx(args)
    try:
        result = hot.hot(ctx, args.platform, args.count)
    except EndpointError as exc:
        return fail(_envelope(exc, "hot"), args)

    bridged = []
    if args.to_search:
        from . import search

        titles = [
            (row.get("title") or "").strip()
            for row in result.get("items", [])[: max(1, min(args.to_search, 5))]
        ]
        titles = [t for t in titles if t]

        def _bridge(title: str):
            found = search.search(ctx, title, args.count,
                                  leg_budget=min(args.leg_budget, 20.0))
            return {"title": title, "posts": found["posts"],
                    "legs": found["legs"], "coverage": found["coverage"]}

        if len(titles) > 1:
            with ThreadPoolExecutor(max_workers=len(titles)) as pool:
                bridged = list(pool.map(_bridge, titles))
        elif titles:
            bridged = [_bridge(titles[0])]
        result["searches"] = bridged

    def renderer(r):
        parts = [header("hot", platform=r.get("label") or r.get("platform"),
                        source=r.get("source"), count=len(r.get("items", [])))]
        for i, row in enumerate(r.get("items", []), start=1):
            parts.append(f"  {i:>3}. {row.get('title')}  {row.get('url') or ''}".rstrip())
        for block in r.get("searches") or []:
            parts.append(section(f"--- X search: {block['title']} ---"))
            parts.append(render_posts(block["posts"]))
        return "\n".join(p for p in parts if p)

    emit(result, args, renderer)
    return 0


def cmd_profile(args) -> int:
    from .endpoints import profile

    ctx = build_ctx(args)
    try:
        result = profile.profile(ctx, args.handle)
    except EndpointError as exc:
        return fail(_envelope(exc, "profile"), args)

    def renderer(r):
        u = r["user"]
        parts = [header("profile", handle=u.get("screen_name"), source=r.get("source"))]
        parts.append(PROSE + f"  followers={u.get('followers')} following={u.get('following')} "
                             f"posts={u.get('posts')} verified={u.get('verified')}")
        parts.append(f"  name: {u.get('name')}")
        if u.get("description"):
            parts.append(f"  bio: {u['description']}")
        return "\n".join(parts)

    emit(result, args, renderer)
    return 0


def _people(args, which: str) -> int:
    from .endpoints import profile

    ctx = build_ctx(args)
    fn = profile.followers if which == "followers" else profile.following
    try:
        result = fn(ctx, args.handle, count=args.count, cursor=args.cursor)
    except EndpointError as exc:
        return fail(_envelope(exc, which), args)

    def renderer(r):
        parts = [header(which, handle=r.get("handle"), count=len(r.get("users", [])),
                        coverage=r.get("coverage"), cursor=r.get("cursor") or "-")]
        for u in r.get("users", []):
            parts.append(f"  @{u.get('screen_name')}  {u.get('name')}  "
                         f"followers={u.get('followers')}")
        parts.append(render_notes(r.get("notes", [])))
        return "\n".join(p for p in parts if p)

    emit(result, args, renderer)
    return 0


def cmd_followers(args) -> int:
    return _people(args, "followers")


def cmd_following(args) -> int:
    return _people(args, "following")


def cmd_search_users(args) -> int:
    from .endpoints import profile

    ctx = build_ctx(args)
    try:
        result = profile.search_users(ctx, args.query, args.count)
    except EndpointError as exc:
        return fail(_envelope(exc, "search-users"), args)

    def renderer(r):
        parts = [header("search-users", q=r.get("query"), source=r.get("source"),
                        count=len(r.get("users", [])), coverage=r.get("coverage"))]
        for u in r.get("users", []):
            bits = [f"@{u.get('screen_name')}", str(u.get("name") or "")]
            if u.get("verified"):
                bits.append("[verified]")
            if u.get("followers") is not None:
                bits.append(f"followers={u.get('followers')}")
            line = "  " + "  ".join(b for b in bits if b)
            bio = (u.get("description") or "").strip().replace("\n", " ")
            if bio:
                line += f"\n      {bio[:160]}"
            parts.append(line)
        parts.append(render_notes(r.get("notes", [])))
        return "\n".join(p for p in parts if p)

    emit(result, args, renderer)
    return 0


def cmd_batch(args) -> int:
    from concurrent.futures import ThreadPoolExecutor
    from . import read

    try:
        with open(args.file, encoding="utf-8") as fh:
            refs = [ln.strip() for ln in fh if ln.strip() and not ln.startswith("#")]
    except OSError as exc:
        return fail(diag.failure("batch", diag.FAILED, f"cannot read {args.file}: {exc}",
                                 ["the file is missing or unreadable"],
                                 ["pass a file with one status URL or id per line"]), args)
    ctx = build_ctx(args)
    fast = bool(getattr(args, "fast", False))
    selected = refs[: args.limit]

    def _one(ref: str):
        handle, post_id = util.parse_ref(ref)
        if not post_id:
            return None, {"ref": ref, "error": "not a status URL or id"}
        try:
            post = read.fetch_post(ctx, post_id, handle, merge=not fast, fast=fast,
                                   prefetch_page=not args.no_complete)
            if not args.no_complete:
                read.complete_post(ctx, post)
            return post.to_dict(), None
        except read.ReadError as exc:
            return None, {"ref": ref, "error": exc.envelope.to_dict()}

    out = []
    failures = []
    if selected:
        workers = max(1, min(args.concurrency, len(selected)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for ok_item, err_item in pool.map(_one, selected):
                if ok_item is not None:
                    out.append(ok_item)
                if err_item is not None:
                    failures.append(err_item)

    result = {"posts": out, "failures": failures, "requested": len(refs)}

    def renderer(r):
        parts = [header("batch", ok=len(r["posts"]), failed=len(r["failures"]))]
        parts.append(render_posts(r["posts"]))
        for f in r["failures"]:
            parts.append(PROSE + f"[xread] failed: {f['ref']}")
        return "\n".join(p for p in parts if p)

    emit(result, args, renderer)
    return 0 if out else 1


def cmd_grok(args) -> int:
    """Ask Grok about X, then optionally resolve the posts it cites."""
    from . import grok

    ctx = build_ctx(args)
    d = diag.Diag(endpoint=grok.NAME)
    try:
        result = grok.ask(ctx, args.prompt, limit_posts=args.posts,
                          model=args.model, timeout=args.timeout, d=d)
    except EndpointError as exc:
        return fail(_envelope(exc, "grok"), args)

    posts = result.pop("posts", [])
    payload = dict(result)
    payload["posts"] = [p.to_dict() for p in posts]
    payload["citations"] = result.get("citations", [])
    payload["diagnostics"] = d.to_dict()
    payload["coverage"] = "complete" if result.get("answer") else "floor"

    def renderer(r):
        parts = [header("grok", backend=r["backend"], model=r["model"],
                        citations=len(r["citations"]), posts=len(r["posts"]))]
        parts.append(section("--- answer ---"))
        body = (r["answer"] or "").strip()
        parts.extend(body.splitlines() or ["(no answer)"])
        if r["citations"]:
            parts.append(section(f"--- cited posts ({len(r['citations'])}) ---"))
            for cite in r["citations"]:
                parts.append(PROSE + f"  {cite.get('url') or cite.get('id')}")
        if r["posts"]:
            parts.append(section("--- cited posts, fetched through the read chain ---"))
            parts.append(render_posts(r["posts"]))
        parts.append(render_notes(r["diagnostics"].get("notes", [])))
        return "\n".join(p for p in parts if p)

    emit(payload, args, renderer)
    return 0


def cmd_media(args) -> int:
    from . import media, read

    handle, post_id = util.parse_ref(args.ref)
    if not post_id:
        return fail(diag.failure("media", diag.NOT_FOUND,
                                 f"could not parse a post id from {args.ref!r}",
                                 ["the input is not a status URL or a bare id"],
                                 ["pass an x.com status URL or a numeric post id"]), args)
    ctx = build_ctx(args)
    try:
        post = read.fetch_post(ctx, post_id, handle)
    except read.ReadError as exc:
        return fail(exc.envelope, args)
    result = media.download(ctx, post, args.out, limit=args.limit)

    def renderer(r):
        parts = [header("media", id=r["post_id"], saved=len(r["saved"]),
                        failed=len(r["failed"]), coverage=r["coverage"])]
        for row in r["saved"]:
            parts.append(PROSE + f"  {row['bytes']:>9}  {row['kind']:<5}  {row['path']}")
        for row in r["failed"]:
            parts.append(PROSE + f"  FAILED  {row['url']}  {row['error']}")
        parts.append(PROSE + f"[xread] note: {r['note']}")
        return "\n".join(p for p in parts if p)

    emit(result, args, renderer)
    return 0 if (result["saved"] or result["requested"] == 0) else 1


def cmd_mcp(args) -> int:
    from . import mcp

    return mcp.serve()


def cmd_status(args) -> int:
    """Probe every endpoint concurrently and report the health matrix."""
    from concurrent.futures import ThreadPoolExecutor

    ctx = build_ctx(args)
    started = time.time()

    fx_shared = {"fxembed": 0, "fxtwitter": 1, "profile": 2, "trends": 3}

    def probe(module):
        # Only stagger endpoints that share api.fxtwitter.com so independent
        # hosts probe immediately in parallel without false 404 bursts.
        slot = fx_shared.get(module.NAME)
        if slot:
            time.sleep(0.15 * slot)
        t0 = time.time()
        try:
            out = module.probe(ctx)
        except Exception as exc:  # noqa: BLE001 - a probe must never raise
            out = {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
        out["latency_ms"] = int((time.time() - t0) * 1000)
        out["endpoint"] = module.NAME
        out["capability"] = module.CAPABILITY
        out["needs_tor"] = bool(getattr(module, "NEEDS_TOR", False))
        out["health"] = ctx.store.health(module.NAME)
        return out

    with ThreadPoolExecutor(max_workers=10) as pool:
        rows = list(pool.map(probe, all_endpoints()))

    from .transport import tor_address, tor_reachable

    addr = tor_address()
    result = {
        "version": __version__,
        "tor": {"configured": addr is not None,
                "reachable": tor_reachable() if addr is not None else False,
                "address": f"{addr[0]}:{addr[1]}" if addr is not None else None},
        "store": {"persistent": ctx.store.persistent, "path": ctx.store.path},
        "endpoints": rows,
        "elapsed_ms": int((time.time() - started) * 1000),
    }

    def renderer(r):
        tor = r["tor"]
        if tor["reachable"]:
            tor_line = f"  tor: reachable ({tor['address']})"
        elif tor["configured"]:
            tor_line = (f"  tor: CONFIGURED BUT UNREACHABLE ({tor['address']}) — "
                        f"search legs try a direct connection; ddg/startpage will "
                        f"likely be challenged")
        else:
            tor_line = ("  tor: not configured — search legs use a direct connection; "
                        "ddg/startpage usually need a Tor exit")
        parts = [header("status", version=r["version"], elapsed_ms=r["elapsed_ms"])]
        parts.append(PROSE + tor_line)
        parts.append(PROSE + f"  store: {'persistent' if r['store']['persistent'] else 'in-memory'} "
                             f"{r['store']['path']}")
        parts.append(PROSE + "")
        parts.append(PROSE + f"  {'endpoint':<14}{'cap':<12}{'state':<8}{'ms':>6}  detail")
        for row in sorted(r["endpoints"], key=lambda x: (x["capability"], x["endpoint"])):
            if row.get("skipped"):
                state = "N/C"
            else:
                state = "OK" if row["ok"] else "DOWN"
            if row["needs_tor"]:
                tor = " (tor)" if r["tor"]["reachable"] else " (prefers tor)"
            else:
                tor = ""
            health = row.get("health") or {}
            parse = health.get("parse_rate")
            extra = f" parse={parse}" if parse is not None else ""
            if health.get("circuit_open"):
                extra += " CIRCUIT-OPEN"
            parts.append(PROSE + f"  {row['endpoint']:<14}{row['capability']:<12}{state:<8}"
                                 f"{row['latency_ms']:>6}  {row.get('detail', '')}{tor}{extra}")
        return "\n".join(parts)

    emit(result, args, renderer)
    return 0


def cmd_watch(args) -> int:
    """Sample recent unique-post activity on comparable source signatures."""
    from . import search, watch
    from .filters import SearchFilters, time_boundary
    now = time.time()
    try:
        window = now - time_boundary(args.window, now)
        if not 60 <= window <= 86400 + 1 or not 1 <= len(args.words) <= 10:
            raise ValueError("window must be 1m–24h and at most 10 keywords per run")
        window_seconds = int(round(window / 60) * 60)
        ctx = build_ctx(args)
        rows = []
        for word in dict.fromkeys(args.words):
            result = search.search(ctx, word, args.count, leg_budget=args.leg_budget,
                                   sort="latest", mode="deep", fresh=True,
                                   filters=SearchFilters(since=args.window))
            rows.append(watch.sample(ctx.store, word, result, window_seconds=window_seconds,
                                     now=time.time(), count=args.count))
    except ValueError as exc:
        return fail(diag.failure("watch", "invalid_arguments", observed=str(exc)), args)

    def renderer(r):
        parts = [header("watch", words=len(r["rows"]), coverage="sampled")]
        for row in r["rows"]:
            parts.append(f"  {row['word']}: posts={row['posts']} engagement={row['engagement']} "
                         f"baseline={row['baseline_posts']} {row['verdict']}")
        return "\n".join(parts)

    emit({"rows": rows, "coverage": "sampled"}, args, renderer)
    return 1 if all(r["verdict"] == "unavailable" for r in rows) else 0


def _median(values: List[int]):
    if not values:
        return None
    s = sorted(values)
    return s[len(s) // 2]


def _envelope(exc: EndpointError, command: str) -> diag.Diag:
    hints = diag.explain(exc.kind, exc.endpoint)
    d = diag.failure(exc.endpoint or command, exc.kind,
                     observed=exc.detail or f"HTTP {exc.status}" if exc.status else exc.detail,
                     causes=hints["causes"], actions=hints["actions"])
    attempt = diag.Attempt(endpoint=exc.endpoint or command)
    attempt.finish(exc.kind, exc.status, exc.detail)
    d.add(attempt)
    return d


# ------------------------------------------------------------------- parser


GLOBAL_DEFAULTS = {
    "json": False,
    "raw": False,
    "budget": None,
    "no_leg": [],
    "no_source": [],
    "concurrency": 6,
}


def _global_flags(parser: argparse.ArgumentParser):
    """Declare the global switches.

    They are declared on both the main parser and every subparser, with
    SUPPRESS defaults, so `xread --json read URL` and `xread read URL --json`
    both work.  A normal default here would let the subparser's default
    overwrite a value the main parser already saw.
    """
    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="structured output")
    parser.add_argument("--raw", action="store_true", default=argparse.SUPPRESS,
                        help="skip untrusted-content wrapping (UNSAFE for agent input)")
    parser.add_argument("--budget", type=float, default=argparse.SUPPRESS,
                        help="wall-clock budget in seconds")
    parser.add_argument("--no-leg", action="append", default=argparse.SUPPRESS,
                        metavar="NAME", help="disable a search leg (repeatable)")
    parser.add_argument("--no-source", action="append", default=argparse.SUPPRESS,
                        metavar="NAME", help="disable a read source (repeatable)")
    parser.add_argument("--concurrency", type=int, default=argparse.SUPPRESS)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="MuseX",
        description="Read-only X (Twitter) access for AI agents. "
                    "No API key, no account, no cookies, no quota.",
    )
    p.add_argument("--version", action="version", version=f"MuseX {__version__}")
    _global_flags(p)

    common = argparse.ArgumentParser(add_help=False)
    _global_flags(common)

    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help_text):
        sp = sub.add_parser(name, parents=[common], help=help_text)
        sp.set_defaults(fn=fn)
        return sp

    sp = add("read", cmd_read, "one post, full detail")
    sp.add_argument("ref")
    sp.add_argument("--fast", action="store_true",
                    help="return on the fastest primary source without waiting to merge")
    sp.add_argument("--no-complete", action="store_true",
                    help="skip article/note completion from the public page")

    sp = add("thread", cmd_thread, "rebuild the whole author thread")
    sp.add_argument("ref")
    sp.add_argument("--max-posts", type=int, default=500)
    sp.add_argument("--max-hops", type=int, default=40)
    sp.add_argument("--no-complete", action="store_true")
    sp.add_argument("--no-replies", action="store_true")

    sp = add("replies", cmd_replies, "the reply section")
    sp.add_argument("ref")
    sp.add_argument("--count", type=int, default=50)
    sp.add_argument("--pages", type=int, default=5)

    sp = add("timeline", cmd_timeline, "an account's recent posts")
    sp.add_argument("handle")
    sp.add_argument("--count", type=int, default=20)
    sp.add_argument("--pages", type=int, default=3)
    sp.add_argument("--cursor", default=None)
    sp.add_argument("--include-replies", action="store_true")

    sp = add("search", cmd_search, "fused multi-source search")
    sp.add_argument("query")
    sp.add_argument("--count", type=int, default=20)
    sp.add_argument("--leg-budget", type=float, default=12.0)
    sp.add_argument("--sort", choices=("balanced", "top", "latest"), default="balanced",
                    help="ranking profile: balanced (default), top (engagement), latest (recency)")
    sp.add_argument("--enrich", action="store_true",
                    help="fetch live metrics/full text for index hits before ranking")
    sp.add_argument("--explain", action="store_true", help="include per-post score breakdown")
    sp.add_argument("--mode", choices=("fast", "balanced", "deep"), default="balanced")
    sp.add_argument("--fresh", action="store_true", help="bypass fused-result cache")
    sp.add_argument("--since", help="UTC ISO date/time or duration e.g. 1h, 7d")
    sp.add_argument("--until", help="exclusive UTC ISO date/time or relative duration")
    sp.add_argument("--from", dest="author", help="exact author handle")
    sp.add_argument("--lang", help="require reported language code (unknown excluded)")
    for metric in ("likes", "views", "reposts", "bookmarks"):
        sp.add_argument("--min-" + metric, type=int)
    sp.add_argument("--exclude-replies", action="store_true", help="exclude replies and unknown reply status")
    sp.add_argument("--has-media", action="store_true")
    sp.add_argument("--exact", action="store_true", help="require literal phrase match")

    sp = add("trends", cmd_trends, "trending topics")
    sp.add_argument("--region", default=None)
    sp.add_argument("--count", type=int, default=20)

    sp = add("hot", cmd_hot, "Chinese-platform hot lists")
    sp.add_argument("platform", nargs="?", default="weibo")
    sp.add_argument("--count", type=int, default=20)
    sp.add_argument("--to-search", type=int, default=0, metavar="N",
                    help="also search X for the top N hot titles (max 5)")
    sp.add_argument("--leg-budget", type=float, default=12.0)

    sp = add("profile", cmd_profile, "an account profile")
    sp.add_argument("handle")

    sp = add("followers", cmd_followers, "an account's followers")
    sp.add_argument("handle")
    sp.add_argument("--count", type=int, default=50)
    sp.add_argument("--cursor", default=None)

    sp = add("following", cmd_following, "accounts an account follows")
    sp.add_argument("handle")
    sp.add_argument("--count", type=int, default=50)
    sp.add_argument("--cursor", default=None)

    sp = add("search-users", cmd_search_users, "search for accounts")
    sp.add_argument("query")
    sp.add_argument("--count", type=int, default=20)

    sp = add("watch", cmd_watch, "keyword velocity against a rolling baseline")
    sp.add_argument("words", nargs="+")
    sp.add_argument("--window", default="1h", help="sample window, e.g. 15m, 1h, 1d")
    sp.add_argument("--count", type=int, default=20)
    sp.add_argument("--leg-budget", type=float, default=12.0)

    sp = add("batch", cmd_batch, "read many posts from a file")
    sp.add_argument("file")
    sp.add_argument("--limit", type=int, default=50)
    sp.add_argument("--fast", action="store_true",
                    help="return on the fastest primary source per post")
    sp.add_argument("--no-complete", action="store_true")

    sp = add("grok", cmd_grok, "ask Grok about X; optionally fetch the posts it cites")
    sp.add_argument("prompt")
    sp.add_argument("--posts", type=int, default=0,
                    help="fetch up to N cited posts through the read chain")
    sp.add_argument("--model", default=None, help="override the Grok model name")
    sp.add_argument("--timeout", type=float, default=60.0)

    sp = add("media", cmd_media, "download a post's images/video posters")
    sp.add_argument("ref")
    sp.add_argument("--out", default="xread-media")
    sp.add_argument("--limit", type=int, default=40)

    add("mcp", cmd_mcp, "run the stdio MCP server")
    add("status", cmd_status, "probe every endpoint and print the health matrix")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    for name, default in GLOBAL_DEFAULTS.items():
        if not hasattr(args, name):
            setattr(args, name, default)
    try:
        return args.fn(args)
    except KeyboardInterrupt:
        sys.stderr.write("\n[xread] interrupted\n")
        return 130
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
