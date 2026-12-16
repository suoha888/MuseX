"""Thread reconstruction and reply graphs.

The walk: go up the reply parents to the root, then come down by discovering
candidate ids from each newest post's page and verifying each one through the
read chain, keeping only the author's own self-reply chain in the body.

Engineering around that walk:

  * verification runs concurrently behind a per-host token bucket and a shared
    wall-clock deadline, instead of strictly serially
  * a failed fetch is recorded as a failed id; it is never folded into the
    "excluded" counter, where it is indistinguishable from someone else's reply
  * the reply graph is built from every conversation id the page exposes, not
    from one page's worth
  * the result always states its coverage: complete, partial, or floor
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set

from . import diag, parsers
from .endpoints import fxembed, page
from .endpoints.base import Ctx, EndpointError
from .model import Post, merge_posts
from .read import ReadError, complete_post, fetch_many, fetch_post

MAX_UP = 500
MAX_HOPS = 40
MAX_CANDIDATES_PER_HOP = 40
MAX_QUOTES = 40

COVERAGE_COMPLETE = "complete"
COVERAGE_PARTIAL = "partial"
COVERAGE_FLOOR = "floor"


@dataclass
class ThreadResult:
    posts: List[Post] = field(default_factory=list)
    ancestors: List[Post] = field(default_factory=list)
    replies: List[Post] = field(default_factory=list)
    quoted: List[Post] = field(default_factory=list)
    excluded_by_design: int = 0
    failed_ids: List[str] = field(default_factory=list)
    partial: bool = False
    hops: int = 0
    notes: List[str] = field(default_factory=list)
    envelope: diag.Diag = field(default_factory=diag.Diag)

    @property
    def coverage(self) -> str:
        if self.partial or self.failed_ids:
            return COVERAGE_PARTIAL
        return COVERAGE_COMPLETE

    def to_dict(self, include_sources: bool = True) -> dict:
        return {
            "posts": [p.to_dict(include_sources) for p in self.posts],
            "ancestors": [p.to_dict(include_sources) for p in self.ancestors],
            "replies": [p.to_dict(include_sources) for p in self.replies],
            "quoted": [p.to_dict(include_sources) for p in self.quoted],
            "excluded_by_design": self.excluded_by_design,
            "failed_ids": self.failed_ids,
            "partial": self.partial,
            "coverage": self.coverage,
            "hops": self.hops,
            "notes": self.notes,
            "diagnostics": self.envelope.to_dict(),
        }


def _by_id(posts: List[Post]) -> Dict[str, Post]:
    return {p.id: p for p in posts}


def _newest(posts: Dict[str, Post]) -> Optional[Post]:
    if not posts:
        return None
    return max(posts.values(), key=lambda p: int(p.id))


def build_thread(ctx: Ctx, start_id: str, handle: Optional[str] = None, *,
                 max_posts: int = MAX_UP, max_hops: int = MAX_HOPS,
                 concurrency: int = 6, complete: bool = True,
                 replies: bool = True, budget_s: float = 90.0) -> ThreadResult:
    """Rebuild the whole author thread around `start_id`.

    Raises ReadError only when the starting post itself cannot be read; every
    later failure degrades the result and is reported in it.
    """
    result = ThreadResult()
    d = result.envelope
    deadline = time.time() + budget_s

    # ---- fire start post, FxEmbed conversation, and status page concurrently at t=0
    from concurrent.futures import ThreadPoolExecutor

    def _seed_conv():
        if not ctx.enabled(fxembed.NAME) or time.time() > deadline:
            return None
        try:
            return fxembed.conversation(ctx, start_id, count=20)
        except EndpointError:
            return None

    def _prefetch_start_page():
        if not ctx.enabled(page.NAME) or time.time() > deadline:
            return None
        try:
            return page.fetch_html(ctx, start_id, handle)
        except EndpointError:
            return None

    with ThreadPoolExecutor(max_workers=3) as boot:
        f_start = boot.submit(fetch_post, ctx, start_id, handle, d=d)
        f_conv = boot.submit(_seed_conv)
        f_page = boot.submit(_prefetch_start_page) if handle else None
        start = f_start.result()
        conv = f_conv.result()
        start_html = f_page.result() if f_page is not None else None

    chain: List[Post] = [start]
    seen: Set[str] = {start.id}
    seeded_by_id: Dict[str, Post] = {start.id: start}
    seeded_replies: List[Post] = []

    if isinstance(conv, dict):
        for p in ([conv.get("root")] if conv.get("root") else []) + list(conv.get("thread") or []):
            if p is None or not p.id:
                continue
            if p.id in seeded_by_id:
                seeded_by_id[p.id].merge(p, fxembed.NAME)
            else:
                seeded_by_id[p.id] = p
        for p in conv.get("replies") or []:
            if p is not None and p.id and p.id not in seeded_by_id:
                seeded_replies.append(p)

    # ---- walk up the reply parents to the root -------------------------
    current = start
    while current.parent_id and len(chain) < max_posts:
        if time.time() > deadline:
            result.partial = True
            result.notes.append("time budget reached during the up-walk")
            break
        parent_id = current.parent_id
        if parent_id in seen:
            break
        parent = seeded_by_id.get(parent_id)
        if parent is None:
            try:
                parent = fetch_post(ctx, parent_id, current.author, d=d)
            except ReadError:
                # a missing ancestor is a real gap; say so instead of stopping silently
                result.failed_ids.append(parent_id)
                result.partial = True
                result.notes.append(
                    f"ancestor {parent_id} could not be read; the thread may start higher up"
                )
                break
        seen.add(parent.id)
        chain.append(parent)
        current = parent

    # The thread is the *requested* author's self-reply chain.  Anchoring on
    # the topmost ancestor instead pushed the requested post into "ancestors"
    # whenever it was itself a reply, so `thread <a reply>` returned somebody
    # else's conversation and not the post that was asked for (measured).
    thread_author = start.author
    body: Dict[str, Post] = {}
    ancestors: List[Post] = []
    for post in chain:
        if thread_author and post.author == thread_author:
            body[post.id] = post
        else:
            ancestors.append(post)
    if not body:
        body = {start.id: start}
    body_ids = set(body)

    # Fold any remaining FxEmbed-seeded thread posts (downward self-replies)
    # and seeded replies before falling back to HTML page candidate discovery.
    progressed = True
    while progressed:
        progressed = False
        for pid, post in sorted(seeded_by_id.items(), key=lambda kv: int(kv[0])):
            if pid in seen:
                continue
            if thread_author and post.author == thread_author and post.parent_id in body_ids:
                seen.add(pid)
                body[pid] = post
                body_ids.add(pid)
                progressed = True

    if replies:
        for post in seeded_replies:
            if post.id in seen:
                continue
            seen.add(post.id)
            if thread_author and post.author == thread_author and post.parent_id in body_ids:
                body[post.id] = post
                body_ids.add(post.id)
            else:
                result.replies.append(post)

    # ---- walk down, verifying candidates from each newest post ---------
    hops = 0
    while hops < max_hops:
        newest = _newest(body)
        if newest is None:
            break
        if time.time() > deadline:
            result.partial = True
            result.notes.append("time budget reached during the down-walk")
            break
        if newest.id == start.id and start_html is not None:
            raw_cands = parsers.candidate_ids(start_html, min_id=newest.id, limit=MAX_CANDIDATES_PER_HOP)
        else:
            raw_cands = page.fetch_candidates(ctx, newest.id, newest.author,
                                              min_id=newest.id, limit=MAX_CANDIDATES_PER_HOP)
        candidates = [i for i in raw_cands if i not in seen]
        if not candidates:
            break
        posts, failed, timed_out = fetch_many(ctx, candidates, concurrency, deadline)
        if timed_out:
            result.partial = True
            result.notes.append("time budget reached while verifying candidates")
        result.failed_ids.extend(failed)

        added_to_body = 0
        for post in posts:
            if post.id in seen:
                continue
            seen.add(post.id)
            if thread_author and post.author == thread_author and post.parent_id in body_ids:
                body[post.id] = post
                body_ids.add(post.id)
                added_to_body += 1
            elif post.parent_id and post.parent_id in seen:
                result.replies.append(post)
            else:
                result.excluded_by_design += 1

        hops += 1
        if added_to_body == 0:
            break

    result.hops = hops
    if hops >= max_hops:
        result.partial = True
        result.notes.append(f"stopped at the {max_hops}-hop limit; the thread may continue")

    # ---- harvest other people's replies from the start post's page -----
    if replies and time.time() <= deadline:
        if start_html is not None:
            ids = parsers.candidate_ids(start_html, limit=MAX_CANDIDATES_PER_HOP)
        else:
            try:
                html = page.fetch_html(ctx, start.id, start.author)
                ids = parsers.candidate_ids(html, limit=MAX_CANDIDATES_PER_HOP)
            except EndpointError as exc:
                d.note(f"reply harvest unavailable: {exc.detail or exc.kind}")
                ids = []
        fresh = [i for i in ids if i not in seen]
        if fresh:
            posts, failed, timed_out = fetch_many(ctx, fresh, concurrency, deadline)
            if timed_out:
                result.partial = True
            result.failed_ids.extend(failed)
            for post in posts:
                if post.id in seen:
                    continue
                seen.add(post.id)
                if post.parent_id and post.parent_id in seen:
                    result.replies.append(post)
                else:
                    result.excluded_by_design += 1

    # ---- follow the quote chain ---------------------------------------
    queue = [p.quoted_id for p in body.values() if p.quoted_id]
    quote_seen: Set[str] = set()
    while queue and len(result.quoted) < MAX_QUOTES and time.time() <= deadline:
        pid = queue.pop(0)
        if not pid or pid in quote_seen or pid in seen:
            continue
        quote_seen.add(pid)
        try:
            quoted = fetch_post(ctx, pid, d=d)
        except ReadError:
            result.failed_ids.append(pid)
            continue
        result.quoted.append(quoted)
        if quoted.quoted_id:
            queue.append(quoted.quoted_id)

    # ---- order and complete -------------------------------------------
    result.posts = sorted(body.values(), key=lambda p: int(p.id))
    result.ancestors = sorted(ancestors, key=lambda p: int(p.id))
    result.replies = merge_posts(result.replies)
    result.replies.sort(key=lambda p: int(p.id))
    result.quoted = merge_posts(result.quoted)

    if complete:
        long_form = [p for p in result.posts if p.is_article or p.is_note]
        for post in long_form:
            if time.time() > deadline:
                result.partial = True
                result.notes.append("time budget reached before long-form completion")
                break
            complete_post(ctx, post, d=d)

    result.failed_ids = sorted(set(result.failed_ids))
    if result.failed_ids:
        d.kind = diag.DEGRADED
    elif result.partial:
        d.kind = diag.DEGRADED
    d.endpoint = "thread"
    d.coverage = result.coverage
    if result.replies:
        result.notes.append(
            "the reply count is a floor: replies hidden behind a login are not reachable"
        )
    return result


def build_replies(ctx: Ctx, post_id: str, handle: Optional[str] = None, *,
                  count: int = 50, pages: int = 5, concurrency: int = 6,
                  budget_s: float = 60.0) -> dict:
    """Collect the reply section, paging the conversation endpoint.

    Combines the paginated conversation endpoint with the conversation ids the
    public page exposes, so the result is not limited to whichever of the two
    happens to answer.
    """
    d = diag.Diag(endpoint="replies")
    deadline = time.time() + budget_s
    collected: List[Post] = []
    cursor: Optional[str] = None
    root: Optional[Post] = None
    partial = False

    for _ in range(max(1, pages)):
        if time.time() > deadline:
            partial = True
            d.note("time budget reached while paging the conversation")
            break
        if len(collected) >= count:
            break
        try:
            page_data = fxembed.conversation(ctx, post_id, count=min(50, count - len(collected)),
                                             cursor=cursor)
        except EndpointError as exc:
            attempt = diag.Attempt(endpoint=fxembed.NAME)
            attempt.finish(exc.kind, exc.status, exc.detail)
            d.add(attempt)
            partial = True
            break
        if root is None and page_data["root"]:
            root = page_data["root"]
        new = [p for p in page_data["replies"] if p.id not in {c.id for c in collected}]
        collected.extend(new)
        cursor = page_data["cursor"]
        if not cursor or not new:
            break
        time.sleep(0.15)

    # supplement from the page's conversation ids only when still below requested count
    if len(collected) < count and time.time() <= deadline:
        known = {p.id for p in collected} | {post_id}
        try:
            html = page.fetch_html(ctx, post_id, handle or (root.author if root else None))
            ids = [i for i in parsers.candidate_ids(html, limit=60) if i not in known]
        except EndpointError as exc:
            d.note(f"page-derived replies unavailable: {exc.detail or exc.kind}")
            ids = []
        if ids and time.time() <= deadline:
            posts, failed, timed_out = fetch_many(ctx, ids[: max(0, count - len(collected))],
                                                  concurrency, deadline, fast=True)
            if timed_out:
                partial = True
            collected.extend(posts)
            if failed:
                d.note(f"{len(failed)} conversation ids could not be verified")
                partial = True

    collected = merge_posts(collected)
    collected.sort(key=lambda p: int(p.id))

    coverage = COVERAGE_PARTIAL if partial else COVERAGE_FLOOR
    d.coverage = coverage
    if partial:
        d.kind = diag.DEGRADED
    d.note("replies hidden behind a login are not reachable; the count is a floor")

    return {
        "root": root.to_dict() if root else None,
        "replies": [p.to_dict() for p in collected[:count]],
        "count": len(collected[:count]),
        "cursor": cursor,
        "partial": partial,
        "coverage": coverage,
        "diagnostics": d.to_dict(),
    }
