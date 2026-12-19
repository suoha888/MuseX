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
import copy
from collections import Counter
from dataclasses import asdict
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

from . import diag, util
from .endpoints import ddg, exa, nitter, searxng, startpage, tavily, you
from .endpoints.base import Ctx, EndpointError
from .model import Post, merge_posts, NUMERIC_FIELDS
from .filters import SearchFilters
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
ENRICH_BUDGET_S = 6.0
SEARCH_CACHE_TTL = 60
FAST_GRACE_AFTER_HIT_S = 1.2
MAX_WAIT_WITH_HITS_S = 3.5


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
        seen = set()
        for rank, post in enumerate(leg.posts, start=1):
            if post.id in seen:
                continue
            seen.add(post.id)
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


class AuthorTimelineLeg:
    NAME = "author_timeline"

    def __init__(self, author):
        self.author = author

    def search(self, ctx, query, count):
        # A known author is better queried directly when anonymous keyword
        # indexes omit recent posts. This is bounded, not historical scraping.
        from .endpoints import profile
        result = profile.timeline(ctx, self.author, count=min(count * 2, 100),
                                  include_replies=True, pages=2)
        terms = query_terms(query)
        return [post for post in result["posts"]
                if post.author and post.author.lower() == self.author and
                text_match(post.text, terms) >= 0.5][:count]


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

    remaining = ctx.remaining()
    limit = min(budget_s, remaining) if remaining is not None else budget_s
    if limit <= 0:
        return LegResult(name=leg.NAME, kind=diag.BUDGET, detail="budget exhausted")
    leg_ctx = Ctx(transport=ctx.transport, budget=ctx.budget, store=ctx.store,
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
             concurrency: int = 7, mode: str = "balanced",
             target: Optional[int] = None) -> List[LegResult]:
    """Dispatch every enabled leg on daemon threads, without straggler or atexit hangs."""
    import queue

    if not legs:
        return []
    started = time.time()
    remaining_budget = ctx.remaining()
    duration = min(leg_budget, remaining_budget) if remaining_budget is not None else leg_budget
    if duration <= 0:
        return [LegResult(name=l.NAME, kind=diag.BUDGET, detail="budget exhausted") for l in legs]
    # All legs share a stop signal through the child budget. Already-running
    # socket IO can finish, but no new leg should begin once it expires.
    child_budget = Budget(duration)
    child = Ctx(transport=ctx.transport, budget=child_budget, store=ctx.store,
                timeout=ctx.timeout, disabled=ctx.disabled)
    q = util.start_daemon_tasks([
        lambda leg=leg: _run_leg(child, leg, query, count, duration)
        for leg in legs
    ])
    results: List[Optional[LegResult]] = [None] * len(legs)
    remaining = len(legs)
    first_hit_at: Optional[float] = None
    unique_ids = set()
    hard_deadline = started + duration
    target = target or count

    while remaining > 0:
        now = time.time()
        soft_limit = hard_deadline
        if first_hit_at is not None and mode != "deep":
            # Only unique IDs count toward the requested number.
            if mode == "fast":
                soft_limit = min(hard_deadline, first_hit_at + FAST_GRACE_AFTER_HIT_S)
            elif len(unique_ids) >= target:
                soft_limit = min(hard_deadline,
                                 max(first_hit_at + FAST_GRACE_AFTER_HIT_S, started + 0.01),
                                 started + MAX_WAIT_WITH_HITS_S)
        timeout = soft_limit - now
        if timeout <= 0:
            break
        try:
            idx, lr, exc = q.get(timeout=timeout)
        except queue.Empty:
            break
        remaining -= 1
        if exc is not None:
            lr = LegResult(name=legs[idx].NAME, kind=diag.FAILED,
                           detail=f"{type(exc).__name__}: {exc}",
                           latency_ms=int((time.time() - started) * 1000))
        results[idx] = lr
        if lr is not None and lr.posts:
            unique_ids.update(p.id for p in lr.posts)
            if first_hit_at is None:
                first_hit_at = time.time()

    child_budget.deadline = time.time()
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
         enriched: Optional[Dict[str, Post]] = None,
         filters: Optional[SearchFilters] = None, bounds=(None, None),
         rejected: Optional[Counter] = None) -> tuple:
    """Merge, de-duplicate by id with field union, and rank by explicit score.

    Returns (posts, per_post_scores, unique_per_leg).
    """
    now = now if now is not None else time.time()
    terms = query_terms(query)

    merged = merge_posts([copy.deepcopy(p) for leg in leg_results for p in leg.posts])
    if enriched:
        for post in merged:
            extra = enriched.get(post.id)
            if extra is not None:
                post.merge(extra)
                # A fresh direct read outranks stale index snippets and counts;
                # even a lower (or zero) observed count can be legitimate.
                for field in ("text", "author", "lang", "timestamp", "created_at", *NUMERIC_FIELDS):
                    value = getattr(extra, field)
                    if value is not None and value != "":
                        setattr(post, field, value)
                        post.sources[field] = extra.sources.get(field, "direct_read")
                if post.author:
                    post.url = util.status_url(post.author, post.id)

    rrf = reciprocal_rank(leg_results)
    max_rrf = max(rrf.values()) if rrf else 0.0

    scored = []
    for post in merged:
        reason = filters.rejection(post, query, bounds) if filters else None
        if reason:
            if rejected is not None:
                rejected[("unknown_" if reason[1] else "excluded_") + reason[0]] += 1
            continue
        s = score_post(post, terms, rrf.get(post.id, 0.0), max_rrf, now, sort=sort)
        scored.append((s, post))
    # stable: equal scores keep the fusion order rather than shuffling
    if sort == "latest":
        scored.sort(key=lambda item: (-(item[1].timestamp or 0), -item[0], item[1].id))
    else:
        scored.sort(key=lambda item: (-item[0], item[1].id))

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


def _enrich_candidates(ctx: Ctx, leg_results: Sequence[LegResult], limit: int,
                       filters: SearchFilters, query: str, sort: str) -> Dict[str, Post]:
    """Enrich bounded, relevant candidates before strict filtering."""
    import queue
    from .read import fetch_post

    merged, _, _ = fuse(leg_results, query, 1000, sort=sort)
    fields = set(filters.required_fields()) | {"likes", "views", "text"}
    need = [p for p in merged if any(getattr(p, f, None) is None or
                                    (f in ("media", "text") and not getattr(p, f))
                                    for f in fields)][:min(limit, 15)]
    remaining = ctx.remaining()
    duration = min(ENRICH_BUDGET_S, remaining) if remaining is not None else ENRICH_BUDGET_S
    if not need or duration <= 0:
        return {}
    budget = Budget(duration)
    child = Ctx(transport=ctx.transport, budget=budget, store=ctx.store,
                timeout=ctx.timeout, disabled=ctx.disabled)
    found = {}
    # Bounded batches avoid making fifteen concurrent post read fan-outs.
    for offset in range(0, len(need), 3):
        if budget.expired():
            break
        batch = need[offset:offset+3]
        q = util.start_daemon_tasks([lambda p=p: fetch_post(child, p.id, p.author)
                                    for p in batch])
        for _ in batch:
            if budget.expired():
                break
            try:
                _, post, exc = q.get(timeout=max(0, budget.remaining()))
            except queue.Empty:
                break
            if post is not None and exc is None:
                found[post.id] = post
    budget.deadline = time.time()
    return found


def search(ctx: Ctx, query: str, count: int = 20, *, legs: Sequence = LEGS,
           leg_budget: float = DEFAULT_LEG_BUDGET, explain: bool = False,
           sort: str = "balanced", enrich: bool = False,
           mode: str = "balanced", filters: Optional[SearchFilters] = None,
           fresh: bool = False) -> dict:
    """Anonymous search. Indexed coverage is never represented as exhaustive."""
    if not isinstance(query, str) or not query.strip() or len(query) > 512:
        raise ValueError("query must contain 1–512 characters")
    if type(count) is not int or not 1 <= count <= 100:
        raise ValueError("count must be an integer from 1 to 100")
    if not isinstance(leg_budget, (int, float)) or not math.isfinite(leg_budget) or not 0 < leg_budget <= 60:
        raise ValueError("leg_budget must be positive and at most 60 seconds")
    if mode not in ("fast", "balanced", "deep") or sort not in SORT_PROFILES:
        raise ValueError("invalid search mode or sort")
    filters = filters or SearchFilters()
    started = time.time()
    bounds = filters.bounds(started)
    active = filters.active()
    legs = tuple(l for l in legs if ctx.enabled(l.NAME))
    if (filters.author and ctx.enabled("author_timeline") and ctx.enabled("profile")
            and any(l in LEGS for l in legs)):
        legs += (AuthorTimelineLeg(filters.author),)
    d = diag.Diag(endpoint="search")
    store = getattr(ctx, "store", None) or getattr(ctx.transport, "store", None)
    # Relative/absolute date requests are always evaluated against fresh data.
    use_cache = store is not None and not fresh and not any(bounds) and not util.env_flag("MUSEX_NO_CACHE", False)
    cache_key = None
    if use_cache:
        cache_key = util.stable_key("search-v2", query.strip(), count, mode, sort, leg_budget,
                                    enrich, explain, repr(asdict(filters)),
                                    ",".join(l.NAME for l in legs), ",".join(sorted(ctx.disabled)))
        cached = store.cache_get(cache_key)
        if isinstance(cached, dict) and cached.get("posts"):
            out = dict(cached)
            out["elapsed_ms"] = int((time.time() - started) * 1000)
            out["cached"] = True
            return out

    candidate_count = min(100, count * (3 if active or mode == "deep" else 1))
    # Strict filters need enough candidate evidence before early return. Fast
    # is still permitted explicitly; balanced with filters uses deep dispatch.
    dispatch_mode = "deep" if active and mode == "balanced" else mode
    leg_results = run_legs(ctx, query, candidate_count, legs=legs, leg_budget=leg_budget,
                           mode=dispatch_mode, target=count)
    enriched = {}
    if (enrich or active or mode == "deep") and not ctx.expired():
        enriched = _enrich_candidates(ctx, leg_results, max(count, 10), filters, query, sort)
    rejected = Counter()
    posts, breakdowns, unique_counts = fuse(leg_results, query, count, sort=sort,
                                           enriched=enriched, filters=filters,
                                           bounds=bounds, rejected=rejected)
    candidate_ids = {p.id for row in leg_results for p in row.posts}
    leg_membership = {pid: [l.name for l in leg_results if any(p.id == pid for p in l.posts)]
                      for pid in candidate_ids}
    for leg in leg_results:
        leg.unique = unique_counts.get(leg.name, 0)
        attempt = diag.Attempt(endpoint=leg.name)
        attempt.finish(leg.kind, None, leg.detail)
        attempt.latency_ms = leg.latency_ms
        d.add(attempt)
    healthy = sum(l.kind == diag.OK for l in leg_results)
    if not healthy:
        d.kind = diag.FAILED
        d.cause("no enabled search leg completed successfully")
        d.action("run musex status to inspect upstream health")
    elif healthy < len(leg_results):
        d.kind = diag.DEGRADED
        d.note(f"{healthy} of {len(leg_results)} legs completed")
    if not posts and healthy:
        d.note("no matching candidates; this does not prove no matching posts exist on X")
    if enriched:
        d.note(f"enriched {len(enriched)} candidate(s)")
    d.coverage = "partial" if healthy else "floor"
    d.note("indexed/mirror results are not exhaustive or a guaranteed live X feed")
    out = {
        "query": query, "sort": sort, "mode": mode, "count": len(posts),
        "posts": [dict(p.to_dict(), discovered_via=leg_membership[p.id],
                       evidence="direct_read" if p.id in enriched else
                       ("mirror" if any(l in leg_membership[p.id] for l in ("nitter", "author_timeline")) else "index"))
                  for p in posts],
        "legs": [l.to_dict() for l in leg_results],
        "elapsed_ms": int((time.time() - started) * 1000),
        "coverage": d.coverage, "diagnostics": d.to_dict(), "cached": False,
        "observed_at": int(time.time()), "candidate_count": len(candidate_ids),
        "returned_target": count, "filters": asdict(filters),
        "filter_rejections": dict(rejected), "enriched_count": len(enriched),
        "source_coverage": {"enabled": len(leg_results), "completed": healthy,
                            "with_hits": sum(bool(l.posts) for l in leg_results)},
        "outcome": "upstream_failure" if not healthy else ("matches" if posts else "no_matches"),
    }
    if explain:
        out["scores"] = {p.id: breakdowns[p.id] for p in posts}
    if cache_key and posts:
        store.cache_put(cache_key, out, SEARCH_CACHE_TTL)
    return out
