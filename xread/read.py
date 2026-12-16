"""The read chain: fetch one post, merging fields across complementary sources.

A single-source reader must choose between a clean body and complete metrics:
the source with the best body usually reports the fewest fields, and the source
with the full metric set often truncates the body.  Taking the first answer
therefore throws data away.  This chain asks the complementary sources and
unions the fields, recording which source supplied each one.

Request budget is bounded: two requests in the good case, five in the worst.
"""
from __future__ import annotations

import threading
from typing import List, Optional, Set, Tuple

from . import diag, util
from .endpoints import fxembed, fxtwitter, oembed, page, syndication, vxtwitter
from .endpoints.base import Ctx, EndpointError
from .model import Post

# syndication gives the best structure (parent, quote, article markers);
# fxembed gives the best metrics (views, bookmarks) and media.
PRIMARY = (syndication, fxembed)
# mirrors and oembed only run when the primaries left the record thin.
FALLBACK = (fxtwitter, vxtwitter, oembed)

ALL_SOURCES = PRIMARY + FALLBACK
COMPLETENESS_FLOOR = 0.5
PRIMARY_MERGE_GRACE_S = 0.5

# Tracks slow primary fetches still completing in background daemon threads so
# an immediate follow-up read hits the already-cached primary in ~1ms instead
# of firing a duplicate request and blocking another PRIMARY_MERGE_GRACE_S.
_IN_FLIGHT_LOCK = threading.Lock()
_IN_FLIGHT_PRIMARY: Set[Tuple[int, str, str]] = set()


class ReadError(Exception):
    def __init__(self, envelope: diag.Diag):
        super().__init__(envelope.kind)
        self.envelope = envelope


def _note_failure(d: diag.Diag, source: str, exc: EndpointError):
    attempt = diag.Attempt(endpoint=source)
    attempt.finish(exc.kind, exc.status, exc.detail)
    d.add(attempt)
    for cause in diag.explain(exc.kind, source)["causes"]:
        d.cause(cause)


def fetch_post(ctx: Ctx, post_id: str, handle: Optional[str] = None, *,
               merge: bool = True, fast: bool = False,
               prefetch_page: bool = False,
               d: Optional[diag.Diag] = None) -> Post:
    """Fetch one post, unioning fields from complementary sources.

    When ``fast=True``, primary sources are raced concurrently and the first
    usable post is returned immediately without waiting for the slower source.
    When ``prefetch_page=True`` and the first responder flags ``is_article``
    or ``is_note``, the status page HTML is fetched in parallel with the merge
    window so ``complete_post`` hits the cache immediately.

    Raises ReadError carrying a full envelope when no source produced a post.
    """
    d = d or diag.Diag()
    post: Optional[Post] = None

    def try_source(source) -> Optional[Post]:
        if not ctx.enabled(source.NAME):
            return None
        try:
            return source.fetch(ctx, post_id, handle)
        except EndpointError as exc:
            _note_failure(d, source.NAME, exc)
        except Exception as exc:  # noqa: BLE001 - one bad source must not kill the chain
            _note_failure(d, source.NAME, EndpointError(diag.FAILED,
                                                        f"{type(exc).__name__}: {exc}",
                                                        None, source.NAME))
        return None

    enabled_primary = [s for s in PRIMARY if ctx.enabled(s.NAME)]
    store_key = id(ctx.store)
    with _IN_FLIGHT_LOCK:
        ready_primary = [
            s for s in enabled_primary
            if (store_key, s.NAME, post_id) not in _IN_FLIGHT_PRIMARY
        ]
    run_primary = ready_primary if ready_primary else enabled_primary

    def try_primary(source) -> Optional[Post]:
        key = (store_key, source.NAME, post_id)
        with _IN_FLIGHT_LOCK:
            _IN_FLIGHT_PRIMARY.add(key)
        try:
            return try_source(source)
        finally:
            with _IN_FLIGHT_LOCK:
                _IN_FLIGHT_PRIMARY.discard(key)

    if len(run_primary) > 1 and (merge or fast):
        import queue
        import time

        q = util.start_daemon_tasks([lambda s=s: try_primary(s) for s in run_primary])
        ordered: List[Optional[Post]] = [None] * len(run_primary)
        remaining_count = len(run_primary)
        first_ok_at: Optional[float] = None
        prefetch_started = False
        while remaining_count > 0:
            if first_ok_at is not None:
                if fast:
                    break
                rem = (first_ok_at + PRIMARY_MERGE_GRACE_S) - time.time()
                if rem <= 0:
                    break
                try:
                    idx, cand, _exc = q.get(timeout=rem)
                except queue.Empty:
                    break
            else:
                idx, cand, _exc = q.get()
            remaining_count -= 1
            ordered[idx] = cand
            if cand is not None:
                if first_ok_at is None:
                    first_ok_at = time.time()
                if prefetch_page and not prefetch_started and (cand.is_article or cand.is_note):
                    prefetch_started = True
                    threading.Thread(
                        target=page.fetch_html,
                        args=(ctx, cand.id, cand.author or handle),
                        daemon=True,
                    ).start()
        for source, candidate in zip(run_primary, ordered):
            if candidate is None:
                continue
            if post is None:
                post = candidate
            else:
                post.merge(candidate, source.NAME)
    else:
        for source in run_primary:
            candidate = try_primary(source)
            if candidate is None:
                continue
            if post is None:
                post = candidate
            else:
                post.merge(candidate, source.NAME)
            if not merge:
                break

    need_fallback = post is None or (not fast and post.completeness() < COMPLETENESS_FLOOR)
    if need_fallback:
        for source in FALLBACK:
            candidate = try_source(source)
            if candidate is None:
                continue
            if post is None:
                post = candidate
            else:
                post.merge(candidate, source.NAME)
            if not merge or post.completeness() >= COMPLETENESS_FLOOR:
                break

    if post is None:
        envelope = diag.failure(
            "read", diag.FAILED,
            observed=f"no source produced a post for id {post_id}",
            causes=["the post may be deleted, protected or age-gated",
                    "every configured read source refused or changed shape"],
            actions=["do not retry in a loop",
                     "run `xread status` to see which read sources still parse",
                     "try a mirror URL if you have one"],
        )
        envelope.attempts = d.attempts
        raise ReadError(envelope)

    d.endpoint = "read"
    if d.attempts and any(a.kind != diag.OK for a in d.attempts):
        d.kind = diag.DEGRADED
    if not post.author:
        d.note("no author resolved; the handle could not be confirmed")
    return post


def complete_post(ctx: Ctx, post: Post, *, want_article: bool = True,
                  want_note: bool = True, d: Optional[diag.Diag] = None) -> Post:
    """Fill in the long-form parts that the read sources truncate.

    Article bodies and note_tweet text live only in the public status page.
    A page failure degrades the record and says so; it never discards what the
    read sources already returned.
    """
    from . import article

    d = d or diag.Diag()
    if not (post.is_article or post.is_note):
        return post
    if not (want_article and post.is_article) and not (want_note and post.is_note):
        return post

    try:
        html = page.fetch_html(ctx, post.id, post.author)
    except EndpointError as exc:
        attempt = diag.Attempt(endpoint=page.NAME)
        attempt.finish(exc.kind, exc.status, exc.detail)
        d.add(attempt)
        d.note("long-form completion unavailable; text may be truncated")
        d.kind = diag.DEGRADED
        return post
    except Exception as exc:  # noqa: BLE001
        d.note(f"long-form completion failed: {type(exc).__name__}")
        d.kind = diag.DEGRADED
        return post

    if post.is_article:
        rebuilt = article.rebuild_article(html, post.article_title, None, post.id)
        for w in rebuilt["warnings"]:
            d.note(f"article: {w}")
        if rebuilt["ok"]:
            post.article_blocks = rebuilt["blocks"]
            post.sources["article_blocks"] = page.NAME
            if rebuilt["text"]:
                post.text = (post.text or "") + "\n\n" + rebuilt["text"] \
                    if post.text else rebuilt["text"]
                post.sources["article_body"] = page.NAME
        if rebuilt["paywalled"]:
            d.note("article appears to be paywalled; the body may be incomplete")
        if rebuilt["candidates"] > 1:
            d.note(f"{rebuilt['candidates']} article bodies were present on the page")

    if post.is_note:
        note = article.extract_note_text(html, post.id, post.text)
        for w in note["warnings"]:
            d.note(f"note: {w}")
        if note["ok"] and note["text"] and len(note["text"]) > len(post.text or ""):
            post.text = note["text"]
            post.sources["note_body"] = f"{page.NAME}:{note['method']}"

    return post


def fetch_many(ctx: Ctx, ids: List[str], concurrency: int = 8,
               deadline: Optional[float] = None, *, fast: bool = False) -> Tuple[List[Post], List[str], bool]:
    """Fetch several posts concurrently, honouring a shared deadline.

    Returns (posts, failed_ids, hit_deadline).  Failures are reported as ids
    rather than swallowed, so the caller can tell "no such post" from
    "this one did not load".
    """
    import time
    from concurrent.futures import ThreadPoolExecutor

    from . import ratelimit

    limiter = ratelimit.bucket_for("cdn.syndication.twimg.com", rate=15.0, burst=10.0)
    posts: List[Post] = []
    failed: List[str] = []
    timed_out = False

    def work(pid: str):
        nonlocal timed_out
        if deadline and time.time() > deadline:
            timed_out = True
            return None, pid
        if not limiter.acquire(budget=3.0):
            return None, pid
        try:
            return fetch_post(ctx, pid, merge=not fast, fast=fast), None
        except ReadError:
            return None, pid
        except Exception:  # noqa: BLE001
            return None, pid

    if not ids:
        return posts, failed, timed_out

    with ThreadPoolExecutor(max_workers=max(1, min(concurrency, len(ids)))) as pool:
        for post, bad in pool.map(work, ids):
            if post is not None:
                posts.append(post)
            if bad is not None:
                failed.append(bad)

    order = {pid: i for i, pid in enumerate(ids)}
    posts.sort(key=lambda p: order.get(p.id, len(order)))
    return posts, failed, timed_out
