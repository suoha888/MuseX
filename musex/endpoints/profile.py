"""User profile, timeline, follower/following lists and user search.

Everything here goes through the public FxEmbed v2 mirror
(``https://api.fxtwitter.com/2``).  No login, no cookie, no write path: the
only requests issued are GETs.

Upstream quirks worth knowing before changing this file:

* ``/2/profile/{handle}/statuses`` answers **404** unless the query string
  carries ``with_replies=1`` (measured).  The parameter is therefore always
  sent, and the ``include_replies`` flag decides what is *returned*: rows
  that are replies to somebody else are dropped from the result.  When the
  upstream does not expose the parent id, nothing is dropped.
* For large accounts the upstream cuts the JSON body in the middle of the
  ``results`` array (the connection closes early).  Truncation is detected
  two ways: the body does not parse as JSON, or the declared
  ``Content-Length`` does not match the number of bytes that arrived.  The
  rows that did arrive are then salvaged one object at a time, and the page
  is retried with a smaller ``count`` because smaller pages truncate less.
* A truncated page loses its cursor (it sits at the end of the body), so
  pagination can stop there; that is reported through ``coverage`` and
  ``notes`` instead of being presented as a complete timeline.
* ``/2/search/users`` is a shallow index and answers with an empty
  ``results`` array more often than not, even for queries that do match.
"""
from __future__ import annotations

import json
import re
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

from .. import diag, model, parsers, safety, util
from ..transport import TransportError
from .base import Ctx, EndpointError, record_parse

NAME = "profile"
EP_TIMELINE = "profile:timeline"
EP_PEOPLE = "profile:people"
EP_SEARCH_USERS = "profile:search-users"
CAPABILITY = "profile"
NEEDS_TOR = False

FX2 = "https://api.fxtwitter.com/2"
MAX_COUNT = 200
MAX_PAGES = 20
MAX_QUERY = 120
MAX_USER_PAGES = 3
MAX_STATUS_ATTEMPTS = 2
FX_SEARCH_USERS_503_TTL = 300

_RESULTS_RE = re.compile(r'"results"\s*:\s*\[')
_CURSOR_RE = re.compile(r'"cursor"\s*:\s*\{[^}]*"bottom"\s*:\s*"([^"]+)"')


# ------------------------------------------------------------------- profile


def profile(ctx, handle, *, fast: bool = False) -> Dict[str, Any]:
    """Return one account's profile.

    The result is ``{"handle", "user", "source", "fetched_at"}`` where
    ``user`` is the normalised profile dict (screen name, name, bio,
    follower counts, join date, ...).
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    handle = _clean_handle(handle)
    user = None
    status = None
    saw_rate_limit = False
    max_rounds = 1 if fast else 2

    def _try_path(path: str):
        resp = _get(ctx, path, cache_ttl=600, retries=0)
        return resp.status, parsers.from_fx_profile(_json(resp))

    for round_no in range(max_rounds):
        paths = (f"{FX2}/profile/{handle}", f"https://api.fxtwitter.com/{handle}")
        q = util.start_daemon_tasks([lambda p=p: _try_path(p) for p in paths])
        for _ in range(len(paths)):
            _idx, val, exc = q.get()
            if exc is not None:
                if isinstance(exc, EndpointError):
                    status = exc.status
                    if exc.kind == diag.RATE_LIMITED:
                        saw_rate_limit = True
                        continue
                    if exc.kind != diag.NOT_FOUND:
                        raise exc
                    continue
                raise exc
            st, cand = val
            status = st
            if cand:
                user = cand
                break
        if not user and not ctx.expired():
            # /2/profile/{handle} occasionally answers 404 for live accounts
            # while /2/profile/{handle}/statuses keeps answering 200.
            try:
                user = _profile_from_statuses(ctx, handle)
                if user:
                    status = 200
            except EndpointError as exc:
                status = exc.status or status
                if exc.kind == diag.RATE_LIMITED:
                    saw_rate_limit = True
        if user or round_no or ctx.expired() or not saw_rate_limit:
            break
        time.sleep(1.0)
    record_parse(ctx, NAME, bool(user))
    if not user:
        raise EndpointError(diag.NOT_FOUND, f"no profile for @{handle}", status, NAME)
    source = user.pop("source", "fxembed") if isinstance(user, dict) else "fxembed"
    return {
        "handle": handle,
        "user": user,
        "source": source,
        "fetched_at": util.iso_from_ts(int(time.time())),
    }


def _profile_from_statuses(ctx: Ctx, handle: str) -> Optional[dict]:
    """Derive a profile from the author record of the account's own timeline."""
    url = f"{FX2}/profile/{handle}/statuses?count=10&with_replies=1"
    resp = _get(ctx, url, cache_ttl=300, retries=0)
    payload = _json(resp)
    rows = payload.get("results")
    if not isinstance(rows, list):
        return None
    wanted = handle.lower()
    for row in rows:
        author = row.get("author") if isinstance(row, dict) else None
        if not isinstance(author, dict):
            continue
        if str(author.get("screen_name") or "").lower() != wanted:
            continue
        user = parsers.from_fx_profile(author)
        if user:
            user["source"] = "fxembed:statuses"
            return user
    return None


# ------------------------------------------------------------------ timeline


def _is_timeline_post(post: model.Post, handle: str, include_replies: bool) -> bool:
    """True when `post` belongs in `handle`'s timeline under `include_replies`.

    FxEmbed `/2/profile/{handle}/statuses?with_replies=1` includes:
      * the account's own original posts (`author == handle`, `parent_id is None`)
      * the account's reposts (`reposted_by == handle`)
      * the account's replies (`parent_id` set) AND other users' context posts
        that the account replied to (`author != handle` and `reposted_by != handle`)
    """
    if include_replies:
        return True
    if post.parent_id:
        return False
    target = handle.lower()
    author = (post.author or "").lower()
    reposter = (post.reposted_by or "").lower()
    if author and author != target and reposter != target:
        return False
    return True


def timeline(ctx, handle, count=20, include_replies=False, cursor=None,
             pages=1) -> Dict[str, Any]:
    """Return a user's timeline.

    The result is ``{"handle", "posts", "cursor", "partial", "coverage",
    "notes", "include_replies", "source"}``.  ``posts`` is a list of
    ``model.Post`` objects, de-duplicated across pages by status id.

    ``coverage`` is honest about what was collected: ``complete`` (the
    requested number of posts was collected and the timeline ended cleanly),
    ``partial`` (some rows are missing - a page was truncated, a page failed
    or the page budget ran out) or ``floor`` (nothing usable came back).
    """
    handle = _clean_handle(handle)
    count = _clamp(count, 1, MAX_COUNT)
    pages = _clamp(pages, 1, MAX_PAGES)
    notes: List[str] = []

    rows: List[dict] = []
    kept_ids: set = set()
    current = cursor
    page_no = 0
    salvaged_any = False
    stop_reason = "enough"
    # FxEmbed `/2/profile/{h}/statuses` frequently returns transient 404/500 or
    # cuts the body mid-stream on large accounts when `count` is 25-50; keeping
    # pages compact (12-20) dramatically lowers disconnects.
    page_size = min(20, max(10, count)) if include_replies else min(20, max(12, count))
    fx_err: Optional[EndpointError] = None

    while page_no < pages and len(kept_ids) < count:
        page_no += 1
        needed = count - len(kept_ids)
        size = max(10, min(page_size, needed + (5 if not include_replies else 0)))
        try:
            batch, next_cursor, salvaged, done = _statuses_page(ctx, handle, size, current, notes)
        except EndpointError as exc:
            fx_err = exc
            if rows:
                # Preserve already-fetched earlier pages instead of failing the command.
                notes.append(f"page {page_no} failed ({exc.detail or exc.kind}); returning earlier pages")
                stop_reason = "pages"
                break
            break
        rows.extend(batch)
        for p in parsers.from_fx2_list({"results": batch}, "results", NAME):
            if _is_timeline_post(p, handle, include_replies):
                kept_ids.add(p.id)
        if salvaged:
            salvaged_any = True
            page_size = max(10, page_size // 2)  # smaller pages truncate less
        if done:
            stop_reason = "exhausted"
            break
        if next_cursor and next_cursor != current:
            current = next_cursor
        else:
            stop_reason = "cursor"
            break  # no forward cursor: pagination cannot continue
    else:
        if page_no >= pages and len(kept_ids) < count:
            stop_reason = "pages"

    posts = model.merge_posts(parsers.from_fx2_list({"results": rows}, "results", NAME))

    if not include_replies:
        kept = [post for post in posts if _is_timeline_post(post, handle, False)]
        dropped = len(posts) - len(kept)
        if dropped:
            notes.append(f"{dropped} reply/context rows dropped (include_replies=False)")
        posts = kept

    # Automatic fallback to Nitter timeline whenever FxEmbed disconnects,
    # returns transient 404/500, or leaves zero usable posts.
    if not posts and not cursor and ctx.enabled("nitter") and not ctx.expired():
        from . import nitter as nitter_ep

        reason = (fx_err.detail or fx_err.kind) if fx_err is not None else "empty result"
        try:
            fallback = nitter_ep.timeline(
                ctx, handle, count=count, include_replies=include_replies,
                cursor=None, pages=pages,
            )
            fallback["notes"] = [
                f"fxembed timeline unavailable ({reason}); fell back to nitter",
                *fallback.get("notes", []),
            ]
            return fallback
        except EndpointError as nexc:
            notes.append(f"nitter timeline fallback failed ({nexc.detail or nexc.kind})")
            if fx_err is not None:
                raise EndpointError(
                    fx_err.kind,
                    f"fxembed ({fx_err.detail or fx_err.kind}); nitter ({nexc.detail or nexc.kind})",
                    fx_err.status,
                    EP_TIMELINE,
                ) from nexc

    if not posts and fx_err is not None:
        raise fx_err

    if len(posts) > count:
        notes.append(f"{len(posts) - count} extra rows past the requested count were dropped")
        posts = posts[:count]

    coverage, partial = _coverage(posts, count, salvaged_any, stop_reason, page_no, pages, notes)

    return {
        "handle": handle,
        "posts": posts,
        "cursor": current,
        "partial": partial,
        "coverage": coverage,
        "notes": notes,
        "include_replies": bool(include_replies),
        "source": "fxembed",
    }


def _statuses_page(ctx: Ctx, handle: str, size: int, cursor: Optional[str],
                    notes: List[str]) -> Tuple[List[dict], Optional[str], bool, bool]:
    """Fetch one statuses page, shrinking it until it arrives whole.

    Returns ``(rows, next_cursor, salvaged, exhausted)``.  ``rows`` are the
    raw status objects, ``salvaged`` says the body had to be salvaged and
    ``exhausted`` says the upstream had no further rows.
    """
    attempt_size = max(10, int(size))
    last_error: Optional[TransportError] = None

    for attempt in range(MAX_STATUS_ATTEMPTS):
        url = _statuses_url(handle, attempt_size, cursor)
        try:
            resp = ctx.transport.get(url, endpoint=EP_TIMELINE, timeout=ctx.slice(12), retries=0,
                                     cache_ttl=600, same_host_only=True)
        except TransportError as exc:
            last_error = exc
            if "circuit open" in (exc.detail or ""):
                raise EndpointError(diag.FAILED, exc.detail, exc.status, EP_TIMELINE)
            if exc.kind == diag.BUDGET:
                raise EndpointError(diag.BUDGET,
                                    "the time budget ran out while paging the timeline",
                                    exc.status, EP_TIMELINE)
            # A true mid-stream cut still leaves usable rows behind; salvage
            # them before paying for a smaller page that may truncate again.
            partial = getattr(exc, "partial", b"") or b""
            if partial:
                rows, salvaged_cursor = _salvage_results(partial)
                if rows:
                    notes.append(
                        f"connection cut mid-body; salvaged {len(rows)} complete rows"[:200]
                    )
                    return rows, salvaged_cursor or cursor, True, False
            notes.append(f"page attempt {attempt + 1}: {exc.kind} ({exc.detail})"[:200])
            if attempt + 1 < MAX_STATUS_ATTEMPTS:
                attempt_size = 10
                _sleep_backoff(ctx, 0.35)
            continue

        if not resp.ok:
            last_error = TransportError(diag.classify_http(resp.status), f"HTTP {resp.status}",
                                        resp.status)
            notes.append(f"page attempt {attempt + 1}: HTTP {resp.status}"[:200])
            # FxEmbed returns transient 404/500 on large pages; retry once with
            # count=10 if we haven't already, otherwise exit quickly to fallback.
            if attempt_size <= 10 or attempt + 1 >= MAX_STATUS_ATTEMPTS:
                break
            attempt_size = 10
            _sleep_backoff(ctx, 0.35)
            continue

        if _content_length_mismatch(resp):
            notes.append("the body was shorter than its Content-Length; the page may be incomplete")

        payload = None
        try:
            payload = resp.json()
        except (ValueError, AttributeError):
            payload = None

        if not isinstance(payload, dict):
            # Truncated body: keep the objects that arrived complete.
            rows, salvaged_cursor = _salvage_results(resp.body)
            if rows:
                notes.append(f"page truncated; salvaged {len(rows)} complete rows"[:200])
                return rows, salvaged_cursor or cursor, True, False
            attempt_size = max(10, attempt_size // 2)
            _sleep_backoff(ctx, min(1 + attempt, 5))
            continue

        raw = payload.get("results")
        rows = raw if isinstance(raw, list) else []
        next_cursor = parsers.cursor_of(payload)
        exhausted = not rows or (len(rows) < attempt_size and not next_cursor)
        return rows, next_cursor, False, exhausted

    if last_error is not None:
        raise EndpointError(last_error.kind, last_error.detail or "the timeline page failed",
                            last_error.status, NAME)
    raise EndpointError(diag.FAILED, "the timeline page could not be fetched", None, NAME)


def _salvage_results(body: bytes) -> Tuple[List[dict], Optional[str]]:
    """Salvage the complete status objects of a truncated body.

    Pure function: bytes in, ``(rows, cursor)`` out, never raises.  The
    ``results`` array is located, and the objects are decoded one at a time
    with ``raw_decode`` until the cut point is reached; the cursor is
    recovered from the body text because it sits at the end and is usually
    the part that got cut.
    """
    try:
        text = body.decode("utf-8", "replace")
    except Exception:
        return [], None
    found = _RESULTS_RE.search(text)
    if not found:
        return [], None
    decoder = json.JSONDecoder()
    rows: List[dict] = []
    index, end = found.end(), len(text)
    while index < end:
        while index < end and text[index] in " \t\r\n,":
            index += 1
        if index >= end or text[index] == "]":
            break
        try:
            obj, index = decoder.raw_decode(text, index)
        except ValueError:
            break  # cut point reached: keep what decoded cleanly
        if isinstance(obj, dict):
            rows.append(obj)
    cursor_match = _CURSOR_RE.search(text)
    cursor = cursor_match.group(1) if cursor_match else None
    return rows, cursor


def _content_length_mismatch(resp) -> bool:
    """True when the body is shorter than the Content-Length it declared."""
    declared = resp.header("Content-Length")
    if not declared:
        return False
    try:
        expected = int(declared)
    except (TypeError, ValueError):
        return False
    return expected != len(resp.body)


def _statuses_url(handle: str, size: int, cursor: Optional[str]) -> str:
    """Build the statuses URL.  ``with_replies=1`` is mandatory (else 404)."""
    query = {"count": max(10, int(size)), "with_replies": "1"}
    if cursor:
        query["cursor"] = cursor
    return f"{FX2}/profile/{handle}/statuses?{urllib.parse.urlencode(query)}"


def _coverage(posts: List[Any], count: int, salvaged: bool, stop_reason: str,
              page_no: int, pages: int, notes: List[str]) -> Tuple[str, bool]:
    """Decide what may honestly be claimed about the collected rows.

    ``stop_reason`` says why the walk ended: ``enough`` (the requested
    number of rows was reached), ``exhausted`` (the upstream ran out of
    rows), ``cursor`` (the upstream stopped handing out a forward cursor)
    or ``pages`` (the page budget ran out).
    """
    if not posts:
        notes.append("no usable rows came back")
        return "floor", True
    if len(posts) >= count:
        if salvaged:
            notes.append("one page was truncated and salvaged; rows may be missing")
        return "complete", False
    if salvaged:
        notes.append("a page was truncated and salvaged; rows may be missing")
        return "partial", True
    if stop_reason == "exhausted":
        notes.append(f"the timeline ended after {len(posts)} posts")
        return "complete", False
    if stop_reason == "cursor":
        notes.append(f"the upstream stopped handing out a cursor after {page_no} page(s); "
                     "more rows may exist")
        return "partial", True
    notes.append(f"stopped after {page_no} of {pages} allowed pages; more rows may exist")
    return "partial", True


# ------------------------------------------------------- followers/following


def followers(ctx, handle, count=50, cursor=None) -> Dict[str, Any]:
    """Return a user's followers.

    The result is ``{"handle", "kind", "users", "cursor", "coverage",
    "partial", "notes", "source"}``; ``users`` is a list of normalised user
    dicts.
    """
    return _people(ctx, handle, "followers", count, cursor)


def following(ctx, handle, count=50, cursor=None) -> Dict[str, Any]:
    """Return the accounts a user follows.

    Same shape as ``followers``.
    """
    return _people(ctx, handle, "following", count, cursor)


def _people(ctx: Ctx, handle: str, which: str, count: int,
            cursor: Optional[str]) -> Dict[str, Any]:
    """Page through a follower/following list until ``count`` rows are held."""
    handle = _clean_handle(handle)
    count = _clamp(count, 1, MAX_COUNT)
    notes: List[str] = []
    users: List[dict] = []
    current = cursor
    page_no = 0
    exhausted = False

    while page_no < MAX_USER_PAGES and len(users) < count:
        page_no += 1
        url = f"{FX2}/profile/{handle}/{which}?count={count}"
        if current:
            url += "&cursor=" + urllib.parse.quote(str(current), safe="")
        resp = _get(ctx, url, cache_ttl=300, endpoint=EP_PEOPLE)
        payload = _json(resp)
        batch = parsers.from_fx2_users(payload)
        users.extend(batch)
        next_cursor = parsers.cursor_of(payload)
        if not batch or not next_cursor or next_cursor == current:
            exhausted = True
            break
        current = next_cursor

    unique: List[dict] = []
    seen = set()
    for user in users:
        name = user.get("screen_name")
        if not name or name in seen:
            continue
        seen.add(name)
        unique.append(user)

    record_parse(ctx, NAME, bool(unique))

    if not unique:
        coverage, partial = "floor", True
        notes.append("the upstream returned no rows")
    elif len(unique) >= count or exhausted:
        coverage, partial = "complete", False
    else:
        coverage, partial = "partial", True
        notes.append(f"stopped after {page_no} of {MAX_USER_PAGES} allowed pages")

    return {
        "handle": handle,
        "kind": which,
        "users": unique[:count],
        "cursor": current,
        "coverage": coverage,
        "partial": partial,
        "notes": notes,
        "source": "fxembed",
    }


# ---------------------------------------------------------------- user search


def search_users(ctx, query, count=20) -> Dict[str, Any]:
    """Search for accounts.

    Tries FxEmbed `/2/search/users` first; when it fails (e.g. HTTP 503 due
    to upstream API limitations) or returns empty, falls back to Nitter's
    public user search (`f=users`).  If both sources fail, raises an
    EndpointError describing the failure rather than pretending no user
    exists.
    """
    text = str(query or "").strip()
    if not text:
        raise EndpointError(diag.FAILED, "the search query is empty", None, NAME)
    if len(text) > MAX_QUERY:
        raise EndpointError(diag.FAILED,
                            f"the search query is longer than {MAX_QUERY} characters", None, NAME)
    count = _clamp(count, 1, MAX_COUNT)

    notes: List[str] = []
    users: List[dict] = []
    cursor: Optional[str] = None
    source = "fxembed"
    fx_err: Optional[EndpointError] = None

    store = getattr(ctx, "store", None) or getattr(getattr(ctx, "transport", None), "store", None)
    fx_503_key = util.stable_key("fxembed", "search-users-unavailable")
    fx_cached_err = store.cache_get(fx_503_key) if store is not None else None

    if fx_cached_err:
        fx_err = EndpointError(diag.FAILED, str(fx_cached_err), 503, EP_SEARCH_USERS)
        notes.append(f"fxembed user search skipped ({fx_cached_err}); using nitter")
    else:
        url = f"{FX2}/search/users?q={urllib.parse.quote(text, safe='')}&count={count}"
        try:
            resp = _get(ctx, url, cache_ttl=300, retries=0, endpoint=EP_SEARCH_USERS)
            payload = _json(resp)
            users = parsers.from_fx2_users(payload)
            cursor = parsers.cursor_of(payload)
            if not users:
                notes.append("fxembed returned no rows; falling back to nitter")
        except EndpointError as exc:
            fx_err = exc
            detail = exc.detail or exc.kind
            if exc.status == 503 and store is not None:
                store.cache_put(fx_503_key, detail, FX_SEARCH_USERS_503_TTL)
            notes.append(f"fxembed user search unavailable ({detail}); falling back to nitter")

    if not users and ctx.enabled("nitter") and not ctx.expired():
        from . import nitter as nitter_ep

        try:
            nitter_users, nitter_cursor = nitter_ep.search_users(ctx, text, count)
        except EndpointError as nexc:
            notes.append(f"nitter user search failed ({nexc.detail or nexc.kind})")
            # Last resort: if the query itself is a valid handle, try a single
            # fast profile lookup so exact handle lookups still succeed quickly.
            direct_handle = safety.safe_handle(text)
            if direct_handle and not ctx.expired():
                try:
                    found_profile = profile(ctx, direct_handle, fast=True)
                    if found_profile and found_profile.get("user"):
                        users = [found_profile["user"]]
                        source = found_profile.get("source") or "fxembed:profile"
                        notes.append("resolved exact handle via profile fallback")
                except EndpointError:
                    pass
            if not users and fx_err is not None:
                raise EndpointError(
                    fx_err.kind,
                    f"fxembed ({fx_err.detail or fx_err.kind}); "
                    f"nitter ({nexc.detail or nexc.kind})",
                    fx_err.status,
                    EP_SEARCH_USERS,
                ) from nexc
        else:
            if nitter_users:
                users = nitter_users
                cursor = nitter_cursor
                source = "nitter"
                notes.append("follower counts are not exposed on Nitter user search cards; "
                             "run `musex profile <handle>` for full stats")
    elif not users and fx_err is not None:
        raise fx_err

    record_parse(ctx, NAME, bool(users))
    if not users:
        notes.append("no accounts matched this query")
    elif cursor:
        notes.append("more rows may exist; upstream returned a pagination cursor")

    return {
        "query": text,
        "users": users[:count],
        "cursor": cursor,
        "coverage": "floor" if not users else ("partial" if cursor else "complete"),
        "partial": bool(cursor) or not users,
        "notes": notes,
        "source": source,
    }


# ------------------------------------------------------------------- helpers


def _clean_handle(handle: Any) -> str:
    """Refuse a handle that is not a handle, before it reaches a URL."""
    clean = safety.safe_handle(handle)
    if not clean:
        raise EndpointError(diag.FAILED,
                            f"invalid handle {handle!r}; expected 1-15 letters, digits or underscores",
                            None, NAME)
    return clean


def _clamp(value: Any, low: int, high: int, default: Optional[int] = None) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return low if default is None else default
    return max(low, min(high, number))


def _get(ctx: Ctx, url: str, cache_ttl: int = 600, retries: int = 2, endpoint: str = NAME):
    """One GET, with the transport errors turned into endpoint errors."""
    try:
        resp = ctx.transport.get(url, endpoint=endpoint, timeout=ctx.slice(15), retries=retries,
                                 cache_ttl=cache_ttl, same_host_only=True)
    except TransportError as exc:
        raise EndpointError(exc.kind, exc.detail or "the request failed", exc.status, endpoint) from exc
    if not resp.ok:
        raise EndpointError(diag.classify_http(resp.status), f"HTTP {resp.status}",
                            resp.status, endpoint)
    return resp


def _json(resp):
    """Parse a JSON object, classifying an unusable payload as drift."""
    try:
        payload = resp.json()
    except (ValueError, AttributeError) as exc:
        raise EndpointError(diag.UPSTREAM_CHANGED, f"payload was not JSON ({exc})",
                            resp.status, NAME) from exc
    if not isinstance(payload, dict):
        raise EndpointError(diag.UPSTREAM_CHANGED, "the payload was not a JSON object",
                            resp.status, NAME)
    return payload


def _sleep_backoff(ctx: Ctx, seconds: float) -> None:
    """Wait before the next attempt, unless the budget is already gone."""
    if seconds <= 0:
        return
    if ctx.expired():
        return
    time.sleep(seconds)


def probe(ctx) -> Dict[str, Any]:
    """Liveness check: read one well-known public profile."""
    try:
        result = profile(ctx, "jack")
    except EndpointError as exc:
        return {"ok": False, "detail": exc.detail or exc.kind}
    except Exception as exc:  # noqa: BLE001 - a probe must never raise
        return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
    user = result.get("user") or {}
    ok = bool(user.get("screen_name"))
    return {"ok": ok, "detail": "parsed" if ok else "payload had no usable profile"}
