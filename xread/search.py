"""Search fusion: multi-leg dispatch, reciprocal-rank fusion, explicit scoring.

Merging several legs by grouping them into fixed priority buckets ranks by
*where a result came from* rather than by how well it answers the query, so a
weak hit from the highest-priority leg outranks a strong hit from any other
one.  Bucket merging also tends to keep only the first source's fields for a
given id.

This module fuses instead:

  * reciprocal rank fusion across legs, so a post that several legs agree on
    rises regardless of which leg found it first
  * an explicit score combining rank agreement, freshness with continuous
    decay, log-scaled engagement and text match
  * field-level union on de-duplication, so the richest view of each post wins
  * per-leg deadlines, so one slow leg cannot hold up the answer
"""
from __future__ import annotations

import math
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

from . import diag, util
from .endpoints import ddg, exa, nitter, searxng, startpage, tavily, you
from .endpoints.base import Ctx, EndpointError
from .model import Post, merge_posts
from .transport import Budget

LEGS = (nitter, searxng, ddg, startpage, tavily, you, exa)

RRF_K = 60.0

# Scoring weights by sort profile: (rrf, text_match, freshness, engagement).
# - balanced: relevance + agreement + engagement without letting 0-like,
#   2-view promo tweets dominate purely for being posted minutes ago.
# - top: favours engagement and cross-leg agreement.
# - latest: favours recency while still rewarding query match.
W_RRF = 1.00
W_MATCH = 0.90
W_FRESH = 0.40
W_ENGAGE = 0.50

SORT_PROFILES = {
    "balanced": (W_RRF, W_MATCH, W_FRESH, W_ENGAGE),
    "top": (0.80, 0.70, 0.20, 1.20),
    "latest": (0.40, 0.50, 1.50, 0.10),
}

FRESHNESS_TAU_HOURS = 48.0
DEFAULT_LEG_BUDGET = 12.0
ENRICH_BUDGET_S = 8.0
SEARCH_CACHE_TTL = 60
FAST_GRACE_AFTER_HIT_S = 2.5
MAX_WAIT_WITH_HITS_S = 6.0


@dataclass
class LegResult:
    name: str
    posts: List[Post] = field(default_factory=list)
    kind: str = diag.OK
    detail: str = ""
    latency_ms: int = 0
    unique: int = 0
    full_match: int = 0

    def to_dict(self):
        out = {
            "name": self.name,
            "returned": len(self.posts),
            "unique": self.unique,
            "latency_ms": self.latency_ms,
            "kind": self.kind,
        }
        if self.full_match:
            out["full_match"] = self.full_match
        if self.detail:
            out["detail"] = self.detail[:200]
        return out


# --------------------------------------------------------------------- terms

_CJK_RE = None


def query_terms(query: str) -> List[str]:
    """Split a query into match terms.

    Latin text splits on whitespace; CJK runs are kept whole as well as
    emitted as bigrams, because a Chinese query has no spaces to split on and
    a bigram is the smallest unit that carries meaning.
    """
    import re

    global _CJK_RE
    if _CJK_RE is None:
        _CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]+")

    if not query:
        return []
    terms: List[str] = []
    for chunk in query.split():
        chunk = chunk.strip().strip('"')
        if not chunk:
            continue
        terms.append(chunk)
        for run in _CJK_RE.findall(chunk):
            if len(run) >= 2:
                for i in range(len(run) - 1):
                    terms.append(run[i:i + 2])
    seen = set()
    out = []
    for t in terms:
        low = t.lower()
        if low not in seen:
            seen.add(low)
            out.append(t)
    return out


def text_match(text: Optional[str], terms: Sequence[str]) -> float:
    """Fraction of query terms present in the text, 0..1."""
    if not text or not terms:
        return 0.0
    low = text.lower()
    hits = sum(1 for t in terms if t.lower() in low)
    return hits / len(terms)


# ------------------------------------------------------------------ scoring


def reciprocal_rank(leg_results: Sequence[LegResult], k: float = RRF_K) -> Dict[str, float]:
    """RRF: a post's score is the sum over legs of 1/(k + rank in that leg)."""
    scores: Dict[str, float] = {}
    for leg in leg_results:
        for rank, post in enumerate(leg.posts, start=1):
            scores[post.id] = scores.get(post.id, 0.0) + 1.0 / (k + rank)
    return scores


def freshness(post: Post, now: float, tau: float = FRESHNESS_TAU_HOURS,
              *, dampen_low_signal: bool = True) -> float:
    """Continuous decay, 1 for brand new, approaching 0 for old.

    A two-tier window (for example "inside 72 hours" versus "older") has no
    decay at all inside the top tier, so a 71-hour-old post with many likes
    outranks a one-hour-old post with few.

    When `dampen_low_signal` is True (the default for `balanced`/`top`),
    posts that are known to have zero engagement and < 20 views get a capped
    freshness score so brand-new spam/promo tweets from guest-index legs do
    not automatically outrank substantive discussions.
    """
    if not post.timestamp:
        return 0.25          # unknown date: neither rewarded nor buried
    age = max(0.0, (now - post.timestamp) / 3600.0)
    score = math.exp(-age / tau)
    if dampen_low_signal and post.engagement() == 0 and post.views is not None and post.views < 20:
        score = min(score, 0.35)
    return score


def engagement_score(post: Post) -> float:
    """Log-scaled, 0..1.  Linear counts let one viral post flatten everything."""
    total = post.engagement()
    if total <= 0:
        return 0.0
    return min(1.0, math.log10(1 + total) / 6.0)


def _weights(sort: str) -> tuple:
    return SORT_PROFILES.get((sort or "balanced").lower(), SORT_PROFILES["balanced"])


def score_post(post: Post, terms: Sequence[str], rrf_score: float,
               max_rrf: float, now: float, *, sort: str = "balanced") -> float:
    w_rrf, w_match, w_fresh, w_engage = _weights(sort)
    norm_rrf = (rrf_score / max_rrf) if max_rrf > 0 else 0.0
    dampen = (sort or "balanced").lower() != "latest"
    return (
        w_rrf * norm_rrf
        + w_match * text_match(post.text, terms)
        + w_fresh * freshness(post, now, dampen_low_signal=dampen)
        + w_engage * engagement_score(post)
    )


def score_breakdown(post: Post, terms: Sequence[str], rrf_score: float,
                    max_rrf: float, now: float, *, sort: str = "balanced") -> Dict[str, float]:
    w_rrf, w_match, w_fresh, w_engage = _weights(sort)
    norm_rrf = (rrf_score / max_rrf) if max_rrf > 0 else 0.0
    dampen = (sort or "balanced").lower() != "latest"
    return {
        "rank": round(w_rrf * norm_rrf, 4),
        "match": round(w_match * text_match(post.text, terms), 4),
        "fresh": round(w_fresh * freshness(post, now, dampen_low_signal=dampen), 4),
        "engage": round(w_engage * engagement_score(post), 4),
    }


# -------------------------------------------------------------------- legs


def _run_leg(ctx: Ctx, leg, query: str, count: int, budget_s: float) -> LegResult:
    """Run one leg under its own deadline.

    Each leg gets a private budget so a slow leg returns what it has instead
    of holding the whole command open.
    """
    started = time.time()
    result = LegResult(name=leg.NAME)
    if not ctx.enabled(leg.NAME):
        result.kind = diag.BUDGET
        result.detail = "disabled for this run"
        return result

    leg_budget = Budget(min(budget_s, ctx.remaining() or budget_s))
    leg_ctx = Ctx(transport=ctx.transport, budget=leg_budget, store=ctx.store,
                  timeout=ctx.timeout, disabled=ctx.disabled)

    try:
        posts = leg.search(leg_ctx, query, count)
    except EndpointError as exc:
        result.kind = exc.kind
        result.detail = exc.detail or exc.kind
    except Exception as exc:  # noqa: BLE001 - one bad leg must not kill the search
        result.kind = diag.FAILED
        result.detail = f"{type(exc).__name__}: {exc}"
    else:
        result.posts = [p for p in posts if p is not None and p.id]
        result.full_match = sum(1 for p in result.posts
                                if p.sources.get("full_match") == "1")
    result.latency_ms = int((time.time() - started) * 1000)
    return result


def run_legs(ctx: Ctx, query: str, count: int, *, legs: Sequence = LEGS,
             leg_budget: float = DEFAULT_LEG_BUDGET,
             concurrency: int = 7) -> List[LegResult]:
    """Dispatch every enabled leg concurrently, without letting one straggler stall the search."""
    from concurrent.futures import FIRST_COMPLETED, wait

    if not legs:
        return []
    started = time.time()
    workers = max(1, min(concurrency, len(legs)))
    executor = ThreadPoolExecutor(max_workers=workers)
    future_to_idx = {
        executor.submit(_run_leg, ctx, leg, query, count, leg_budget): idx
        for idx, leg in enumerate(legs)
    }
    results: List[Optional[LegResult]] = [None] * len(legs)
    pending = set(future_to_idx.keys())
    first_hit_at: Optional[float] = None
    total_posts = 0
    hard_deadline = started + max(1.0, min(leg_budget, ctx.remaining() or leg_budget))

    try:
        while pending:
            now = time.time()
            if first_hit_at is not None:
                soft_limit = min(
                    hard_deadline,
                    started + min(leg_budget, MAX_WAIT_WITH_HITS_S),
                    first_hit_at + FAST_GRACE_AFTER_HIT_S if total_posts >= count else hard_deadline,
                )
            else:
                soft_limit = hard_deadline
            timeout = soft_limit - now
            if timeout <= 0:
                break
            done, pending = wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
            if not done:
                break
            for fut in done:
                idx = future_to_idx[fut]
                try:
                    lr = fut.result()
                except Exception as exc:  # noqa: BLE001
                    lr = LegResult(name=legs[idx].NAME, kind=diag.FAILED,
                                   detail=f"{type(exc).__name__}: {exc}",
                                   latency_ms=int((time.time() - started) * 1000))
                results[idx] = lr
                if lr.posts:
                    total_posts += len(lr.posts)
                    if first_hit_at is None:
                        first_hit_at = time.time()
    finally:
        executor.shutdown(wait=False)

    elapsed_ms = int((time.time() - started) * 1000)
    for idx, res in enumerate(results):
        if res is None:
            results[idx] = LegResult(
                name=legs[idx].NAME,
                kind=diag.BUDGET,
                detail="straggler leg skipped after faster legs answered",
                latency_ms=elapsed_ms,
            )
    return [r for r in results if r is not None]


# -------------------------------------------------------------------- fusion


def fuse(leg_results: Sequence[LegResult], query: str, count: int,
         now: Optional[float] = None, *, sort: str = "balanced",
         enriched: Optional[Dict[str, Post]] = None) -> tuple:
    """Merge, de-duplicate by id with field union, and rank by explicit score.

    Returns (posts, per_post_scores, unique_per_leg).
    """
    now = now if now is not None else time.time()
    terms = query_terms(query)

    merged = merge_posts([p for leg in leg_results for p in leg.posts])
    if enriched:
        for post in merged:
            extra = enriched.get(post.id)
            if extra is not None:
                post.merge(extra)

    rrf = reciprocal_rank(leg_results)
    max_rrf = max(rrf.values()) if rrf else 0.0

    scored = []
    for post in merged:
        s = score_post(post, terms, rrf.get(post.id, 0.0), max_rrf, now, sort=sort)
        scored.append((s, post))
    # stable: equal scores keep the fusion order rather than shuffling
    scored.sort(key=lambda item: -item[0])

    posts = [p for _, p in scored]
    breakdowns = {
        p.id: score_breakdown(p, terms, rrf.get(p.id, 0.0), max_rrf, now, sort=sort)
        for _, p in scored
    }

    # a leg's "unique" is what it contributed that no earlier leg had
    unique_counts: Dict[str, int] = {}
    seen: set = set()
    for leg in leg_results:
        ids = {p.id for p in leg.posts}
        unique_counts[leg.name] = len(ids - seen)
        seen |= ids

    return posts[:count], breakdowns, unique_counts


def _enrich_candidates(ctx: Ctx, leg_results: Sequence[LegResult], limit: int) -> Dict[str, Post]:
    """Fetch full metrics/text for index-only hits that lack engagement counts."""
    from .read import fetch_many

    merged = merge_posts([p for leg in leg_results for p in leg.posts])
    need = [p.id for p in merged if p.likes is None][: max(1, min(limit, 15))]
    if not need:
        return {}
    deadline = time.time() + min(ENRICH_BUDGET_S, ctx.remaining() or ENRICH_BUDGET_S)
    fetched, _failed, _timed_out = fetch_many(ctx, need, concurrency=6, deadline=deadline)
    return {p.id: p for p in fetched}


def search(ctx: Ctx, query: str, count: int = 20, *, legs: Sequence = LEGS,
           leg_budget: float = DEFAULT_LEG_BUDGET, explain: bool = False,
           sort: str = "balanced", enrich: bool = False) -> dict:
    """Run the whole search and return a structured result."""
    d = diag.Diag(endpoint="search")
    started = time.time()
    mode = (sort or "balanced").lower()
    if mode not in SORT_PROFILES:
        mode = "balanced"

    store = getattr(ctx, "store", None) or getattr(getattr(ctx, "transport", None), "store", None)
    use_cache = store is not None and util.env_flag("XREAD_NO_CACHE", False) is False
    cache_key = None
    if use_cache:
        cache_key = util.stable_key(
            "search",
            query.strip().lower(),
            count,
            mode,
            int(bool(enrich)),
            int(bool(explain)),
            ",".join(l.NAME for l in legs),
            ",".join(sorted(ctx.disabled)),
        )
        cached = store.cache_get(cache_key)
        if isinstance(cached, dict) and cached.get("posts"):
            out = dict(cached)
            out["elapsed_ms"] = int((time.time() - started) * 1000)
            out["cached"] = True
            return out

    leg_results = run_legs(ctx, query, count, legs=legs, leg_budget=leg_budget)
    enriched: Dict[str, Post] = {}
    if enrich and not ctx.expired():
        enriched = _enrich_candidates(ctx, leg_results, max(count, 10))
    posts, breakdowns, unique_counts = fuse(leg_results, query, count,
                                            sort=mode, enriched=enriched)

    for leg in leg_results:
        leg.unique = unique_counts.get(leg.name, 0)
        attempt = diag.Attempt(endpoint=leg.name)
        attempt.finish(leg.kind, None, leg.detail)
        attempt.latency_ms = leg.latency_ms
        d.add(attempt)

    working = [l for l in leg_results if l.posts]
    if not posts:
        d.kind = diag.FAILED
        d.cause("every enabled search leg returned nothing")
        d.action("run `xread status` to see which legs still parse")
        d.action("without Tor, DuckDuckGo and Startpage are typically challenged; "
                 "Nitter, Tavily, You.com and Exa run direct")
    elif not working or len(working) < len(leg_results):
        d.kind = diag.DEGRADED
        d.note(f"{len(working)} of {len(leg_results)} legs returned results")

    if enriched:
        d.note(f"enriched {len(enriched)} index hit(s) with live metrics via the read chain")

    d.coverage = "complete" if len(working) == len(leg_results) else "partial"
    d.note("search legs are search-engine indexes, not the live timeline; "
           "very recent posts may be missing")

    out = {
        "query": query,
        "sort": mode,
        "count": len(posts),
        "posts": [p.to_dict() for p in posts],
        "legs": [l.to_dict() for l in leg_results],
        "elapsed_ms": int((time.time() - started) * 1000),
        "coverage": d.coverage,
        "diagnostics": d.to_dict(),
    }
    if explain:
        out["scores"] = breakdowns
    if cache_key and posts:
        store.cache_put(cache_key, out, SEARCH_CACHE_TTL)
    return out
