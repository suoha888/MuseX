"""Pure parsers for the core payload shapes.

Every function here is a pure function: bytes/dict in, `Post`/list out, no
network, no globals.  That is deliberate — it makes the whole parsing surface
unit-testable against fixtures, so an upstream field rename shows up as a
failing test instead of a silently empty result.

All parsers are defensive: a missing field yields None rather than raising, and
a payload that cannot produce a post id yields None so the caller can try the
next source.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from . import safety, util
from .model import Post

# ------------------------------------------------------------------ helpers


def _first(d: Dict[str, Any], *keys, default=None):
    for k in keys:
        if isinstance(d, dict) and d.get(k) not in (None, ""):
            return d[k]
    return default


def _author_of(d: Dict[str, Any]) -> Dict[str, Any]:
    a = d.get("author") or d.get("user") or {}
    return a if isinstance(a, dict) else {}


def _reply_parent_id(obj: Dict[str, Any]) -> Optional[str]:
    """Extract parent status id across FxEmbed v1/v2 shapes.

    FxEmbed v2 nests the parent as ``replying_to: {"screen_name": ...,
    "status": "<id>", ...}`` rather than a flat ``replying_to_status_id``.
    """
    direct = util.clean_id(_first(
        obj,
        "replying_to_status_id",
        "replying_to_status",
        "in_reply_to_status_id_str",
        "in_reply_to_status_id",
    ))
    if direct:
        return direct
    rep = obj.get("replying_to")
    if isinstance(rep, dict):
        pid = util.clean_id(_first(rep, "status", "status_id", "id"))
        if pid:
            return pid
        url = rep.get("url")
        if isinstance(url, str):
            return util.parse_ref(url)[1]
    elif isinstance(rep, str):
        pid = util.clean_id(rep)
        if pid:
            return pid
    return None


def _reply_known(obj):
    # Absence in a search snippet is not proof that a post is not a reply.
    if _reply_parent_id(obj):
        return True
    for key in ("is_reply", "isReply"):
        if type(obj.get(key)) is bool:
            return obj[key]
    for key in ("in_reply_to_status_id_str", "in_reply_to_status_id", "replying_to"):
        if key in obj and obj[key] is None:
            return False
    return None


def _reposted_by(obj: Dict[str, Any]) -> Optional[str]:
    rb = obj.get("reposted_by") or obj.get("retweeted_by")
    if isinstance(rb, dict):
        return safety.safe_handle(_first(rb, "screen_name", "username", "handle"))
    if isinstance(rb, str):
        return safety.safe_handle(rb)
    return None


def _media_list(media) -> List[dict]:
    """Normalise and de-duplicate the several media shapes upstreams use."""
    out: List[dict] = []
    seen = set()

    def add(url, mtype, thumb=None):
        clean = safety.safe_url(url)
        if not clean or clean in seen:
            return
        seen.add(clean)
        entry = {"url": clean, "type": mtype}
        if thumb is not None:
            entry["thumbnail"] = safety.safe_url(thumb) if thumb else None
        out.append(entry)

    if not media:
        return out
    if isinstance(media, list):
        for m in media:
            if isinstance(m, dict):
                url = _first(m, "url", "media_url", "src")
                if url:
                    add(url, m.get("type") or "photo")
        return out
    if isinstance(media, dict):
        for kind in ("photos", "videos", "gifs", "all"):
            for m in media.get(kind) or []:
                if not isinstance(m, dict):
                    continue
                url = _first(m, "url", "media_url", "src")
                if url:
                    mtype = "video" if kind in ("videos", "gifs") else (m.get("type") or "photo")
                    add(url, mtype, m.get("thumbnail_url") or m.get("preview") or "")
    return out


# -------------------------------------------------------------- syndication


def from_syndication(d: Any, endpoint: str = "syndication") -> Optional[Post]:
    """Parse the tweet-result payload.

    Returns None for tombstones, non-Tweet payloads, or anything without an id.
    """
    if not isinstance(d, dict):
        return None
    if d.get("__typename") not in (None, "Tweet"):
        return None
    pid = util.clean_id(_first(d, "id_str", "id"))
    if not pid:
        return None
    user = _author_of(d)
    article = d.get("article") if isinstance(d.get("article"), dict) else None
    post = Post(
        id=pid,
        author=safety.safe_handle(_first(user, "screen_name", "username")),
        author_name=_first(user, "name"),
        text=_first(d, "full_text", "text"),
        lang=_first(d, "lang", "language"),
        is_reply=_reply_known(d),
        created_at=_first(d, "created_at"),
        timestamp=util.parse_timestamp(_first(d, "created_at")),
        parent_id=util.clean_id(_first(d, "in_reply_to_status_id_str", "in_reply_to_status_id")),
        quoted_id=util.clean_id((d.get("quoted_tweet") or {}).get("id_str")
                                if isinstance(d.get("quoted_tweet"), dict) else None),
        likes=util.parse_count(_first(d, "favorite_count")),
        reposts=util.parse_count(_first(d, "retweet_count")),
        replies=util.parse_count(_first(d, "conversation_count", "reply_count")),
        views=util.parse_count(_first(d, "view_count")),
        is_article=bool(article),
        is_note=bool(d.get("is_note_tweet") or d.get("note_tweet")),
        article_title=(article or {}).get("title"),
        media=_media_list(d.get("media") or d.get("photos")),
    )
    if article and article.get("preview_text"):
        post.sources["article_preview"] = endpoint
        post.article_title = post.article_title or article.get("title")
    post.mark_all(endpoint)
    return post


def is_tombstone(d: Any) -> bool:
    return isinstance(d, dict) and d.get("__typename") == "TweetTombstone"


def tombstone_reason(d: Any) -> str:
    if not isinstance(d, dict):
        return ""
    text = _first(d, "text", "tombstone_text") or ""
    reason = _first(d, "reason") or ""
    return str(text or reason)[:300]


# --------------------------------------------------------------- fxtwitter


def from_fx_tweet(t: Any, endpoint: str = "fxtwitter") -> Optional[Post]:
    """Parse a fxtwitter / FxEmbed v1 tweet object."""
    if not isinstance(t, dict):
        return None
    pid = util.clean_id(_first(t, "id", "id_str", "tweet_id"))
    if not pid:
        return None
    author = _author_of(t)
    quote = t.get("quote") if isinstance(t.get("quote"), dict) else None
    article = t.get("article") if isinstance(t.get("article"), dict) else None
    post = Post(
        id=pid,
        author=safety.safe_handle(_first(author, "screen_name", "username", "handle")),
        author_name=_first(author, "name"),
        reposted_by=_reposted_by(t),
        text=_first(t, "text", "full_text"),
        lang=_first(t, "lang", "language"),
        is_reply=_reply_known(t),
        created_at=_first(t, "created_at", "created_timestamp"),
        timestamp=util.parse_timestamp(_first(t, "created_timestamp", "created_at")),
        url=safety.safe_url(_first(t, "url")),
        parent_id=_reply_parent_id(t),
        quoted_id=util.clean_id((quote or {}).get("id")),
        likes=util.parse_count(_first(t, "likes", "favorite_count")),
        reposts=util.parse_count(_first(t, "retweets", "retweet_count")),
        replies=util.parse_count(_first(t, "replies", "reply_count")),
        views=util.parse_count(_first(t, "views", "view_count")),
        bookmarks=util.parse_count(_first(t, "bookmarks")),
        is_article=bool(article),
        is_note=bool(t.get("is_note_tweet")),
        article_title=(article or {}).get("title"),
        media=_media_list(t.get("media")),
    )
    post.mark_all(endpoint)
    return post


def from_vx_flat(p: Any, endpoint: str = "vxtwitter") -> Optional[Post]:
    """Parse vxtwitter's flat status object.

    vxtwitter does *not* wrap the post in ``{"tweet": ...}``: the fields sit at
    the top level and use its own names (``tweetID``, ``user_screen_name``,
    ``date_epoch``).  Running it through the fxtwitter parser therefore
    produced "payload had no usable post" on a perfectly good 200 response,
    which is why this source showed as DOWN while its upstream was healthy.
    """
    if not isinstance(p, dict):
        return None
    pid = util.clean_id(_first(p, "tweetID", "tweet_id", "id", "id_str"))
    if not pid:
        return None
    text = _first(p, "text", "full_text")
    media = _media_list(p.get("media_extended")) or _media_list(p.get("mediaURLs"))
    quoted_id = None
    qrt = p.get("qrtURL") or p.get("qrt")
    if isinstance(qrt, str):
        quoted_id = util.parse_ref(qrt)[1]
    post = Post(
        id=pid,
        author=safety.safe_handle(_first(p, "user_screen_name", "user_name_screen")),
        author_name=_first(p, "user_name"),
        text=text,
        created_at=_first(p, "date"),
        timestamp=util.parse_timestamp(_first(p, "date_epoch", "date")),
        url=safety.safe_url(_first(p, "tweetURL")),
        parent_id=util.clean_id(_first(p, "replyingToID", "replying_to")),
        quoted_id=quoted_id,
        likes=util.parse_count(_first(p, "likes", "favorites")),
        reposts=util.parse_count(_first(p, "retweets", "reposts")),
        replies=util.parse_count(_first(p, "replies")),
        views=util.parse_count(_first(p, "views", "view_count")),
        bookmarks=util.parse_count(_first(p, "bookmarks")),
        is_article=bool(p.get("article")),
        is_note=bool(p.get("is_note_tweet")),
        article_title=(p.get("article") or {}).get("title") if isinstance(p.get("article"), dict) else None,
        media=media,
    )
    post.mark_all(endpoint)
    return post


def unwrap_fx(payload: Any) -> Optional[dict]:
    """fxtwitter v1 wraps the post in {"tweet": {...}}; some mirrors do not."""
    if not isinstance(payload, dict):
        return None
    if isinstance(payload.get("tweet"), dict):
        return payload["tweet"]
    if isinstance(payload.get("status"), dict):
        return payload["status"]
    if payload.get("id") or payload.get("id_str"):
        return payload
    return None


# ------------------------------------------------------------------ FxEmbed v2


def from_fx2_status(s: Any, endpoint: str = "fxembed") -> Optional[Post]:
    if not isinstance(s, dict):
        return None
    pid = util.clean_id(_first(s, "id", "id_str"))
    if not pid:
        return None
    author = _author_of(s)
    quote = s.get("quote") or s.get("quoted") or {}
    post = Post(
        id=pid,
        author=safety.safe_handle(_first(author, "screen_name", "username", "handle")),
        author_name=_first(author, "name"),
        reposted_by=_reposted_by(s),
        text=_first(s, "text", "full_text"),
        lang=_first(s, "lang", "language"),
        is_reply=_reply_known(s),
        created_at=_first(s, "created_at", "created_timestamp"),
        timestamp=util.parse_timestamp(_first(s, "created_timestamp", "created_at")),
        url=safety.safe_url(_first(s, "url")),
        parent_id=_reply_parent_id(s),
        quoted_id=util.clean_id(quote.get("id") if isinstance(quote, dict) else None),
        likes=util.parse_count(_first(s, "likes", "favorite_count")),
        reposts=util.parse_count(_first(s, "reposts", "retweet_count")),
        replies=util.parse_count(_first(s, "replies", "reply_count")),
        views=util.parse_count(_first(s, "views", "view_count")),
        bookmarks=util.parse_count(_first(s, "bookmarks")),
        is_article=bool(s.get("article")),
        is_note=bool(s.get("is_note_tweet")),
        article_title=(s.get("article") or {}).get("title") if isinstance(s.get("article"), dict) else None,
        media=_media_list(s.get("media")),
    )
    post.mark_all(endpoint)
    return post


def from_fx2_list(payload: Any, key: str = "results", endpoint: str = "fxembed") -> List[Post]:
    """Parse a list-bearing v2 payload into posts, skipping unparseable rows."""
    if not isinstance(payload, dict):
        return []
    rows = payload.get(key)
    if not isinstance(rows, list):
        return []
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        candidate = row.get("status") if isinstance(row.get("status"), dict) else row
        post = from_fx2_status(candidate, endpoint)
        if post:
            out.append(post)
    return out


def from_fx2_conversation(payload: Any, endpoint: str = "fxembed") -> Dict[str, Any]:
    """Split a conversation payload into root / thread / replies / cursor."""
    out = {"root": None, "thread": [], "replies": [], "cursor": None, "has_more": False}
    if not isinstance(payload, dict):
        return out
    root = payload.get("status") or payload.get("tweet") or payload.get("root")
    out["root"] = from_fx2_status(root, endpoint) if isinstance(root, dict) else None
    out["thread"] = from_fx2_list(payload, "thread", endpoint)
    out["replies"] = from_fx2_list(payload, "replies", endpoint)
    cursor = payload.get("cursor")
    if isinstance(cursor, dict):
        out["cursor"] = cursor.get("bottom") or cursor.get("next")
    elif isinstance(cursor, str):
        out["cursor"] = cursor
    out["has_more"] = bool(out["cursor"])
    return out


def from_fx2_users(payload: Any, key: str = "results") -> List[dict]:
    """Parse a user list payload into normalised user dicts."""
    if not isinstance(payload, dict):
        return []
    rows = payload.get(key)
    if not isinstance(rows, list):
        return []
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        u = row.get("user") if isinstance(row.get("user"), dict) else row
        handle = safety.safe_handle(_first(u, "screen_name", "username", "handle"))
        if not handle:
            continue
        out.append({
            "screen_name": handle,
            "name": _first(u, "name"),
            "description": util.truncate(_first(u, "description", "bio") or "", 400),
            "followers": util.parse_count(_first(u, "followers", "followers_count")),
            "following": util.parse_count(_first(u, "following", "friends_count")),
            "verified": bool(u.get("verified")),
            "url": safety.safe_url(_first(u, "url")),
        })
    return out


def cursor_of(payload: Any) -> Optional[str]:
    if not isinstance(payload, dict):
        return None
    c = payload.get("cursor")
    if isinstance(c, dict):
        return c.get("bottom") or c.get("next")
    if isinstance(c, str):
        return c
    return None


# -------------------------------------------------------------------- oembed

_BLOCKQUOTE_RE = re.compile(r"<blockquote[^>]*>(.*?)</blockquote>", re.S | re.I)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_URL_IN_TEXT_RE = re.compile(r"https?://\S+")


def from_oembed(payload: Any, post_id: str, endpoint: str = "oembed") -> Optional[Post]:
    """Parse a publish.twitter.com oembed payload.

    oembed carries only the rendered text and the author name — no metrics, no
    parent, no thread.  It exists as a last-resort source of the text when the
    richer endpoints are all refusing, not as a primary source.
    """
    if not isinstance(payload, dict):
        return None
    html = payload.get("html") or ""
    body = _BLOCKQUOTE_RE.search(html)
    text = _TAG_STRIP_RE.sub("", body.group(1) if body else html)
    import html as html_mod

    text = html_mod.unescape(text).strip()
    if not text:
        return None
    author_name = _first(payload, "author_name")
    author_url = _first(payload, "author_url") or ""
    handle = None
    m = re.search(r"(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})", author_url)
    if m:
        handle = m.group(1)
    post = Post(
        id=str(post_id),
        author=handle,
        author_name=author_name,
        text=text,
        url=safety.safe_url(_first(payload, "url")),
        timestamp=None,
    )
    post.mark_all(endpoint)
    return post


def from_fx_profile(payload: Any) -> Optional[dict]:
    if not isinstance(payload, dict):
        return None
    u = payload.get("user") if isinstance(payload.get("user"), dict) else payload
    handle = safety.safe_handle(_first(u, "screen_name", "username", "handle"))
    if not handle:
        return None
    verification = u.get("verification") if isinstance(u.get("verification"), dict) else {}
    return {
        "screen_name": handle,
        "name": _first(u, "name"),
        "description": util.truncate(_first(u, "description", "bio") or "", 800),
        "followers": util.parse_count(_first(u, "followers", "followers_count")),
        "following": util.parse_count(_first(u, "following", "friends_count")),
        # FxEmbed v2 names the post count "statuses"; v1 calls it "tweets".
        "posts": util.parse_count(_first(u, "statuses", "tweets", "statuses_count")),
        "verified": bool(verification.get("verified") or u.get("verified")),
        "created_at": _first(u, "joined", "created_at"),
        "location": _first(u, "location"),
        "url": safety.safe_url(_first(u, "website", "url")),
    }


# ------------------------------------------------------------------- trends


def from_fx_trends(payload: Any) -> List[dict]:
    if not isinstance(payload, dict):
        return []
    rows = payload.get("trends") or payload.get("results") or []
    out = []
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, str):
            out.append({"name": row, "context": None, "volume": None})
        elif isinstance(row, dict):
            name = _first(row, "name", "trend", "query")
            if name:
                out.append({
                    "name": str(name)[:120],
                    "context": util.truncate(_first(row, "context", "description") or "", 200),
                    "volume": util.parse_count(_first(row, "volume", "tweet_count", "tweets")),
                    "url": safety.safe_url(_first(row, "url")),
                })
    return out


# ----------------------------------------------------------- generic HTML ids

_STATUS_PATH_ID_RE = re.compile(r"/[A-Za-z0-9_]{1,15}/status(?:es)?/(\d{15,25})")
_CONV_ID_RE = re.compile(r"conversationthread-(\d{15,25})")
_REST_ID_RE = re.compile(r'\\?"rest_id\\?"\s*:\s*\\?"(\d{15,25})\\?"')
_USER_MARKER_RE = re.compile(r'__typename\\?"\s*:\s*\\?"User\\?"|user_results', re.I)


def candidate_ids(html: str, min_id: Optional[str] = None, limit: int = 60) -> List[str]:
    """Extract candidate status ids from a public status page.

    Uses only structured status markers (status URLs, conversation-thread
    entries, and non-User ``rest_id`` fields — supporting both plain and
    JS-escaped JSON).  Loose 19-digit scans are intentionally omitted because
    they harvest user/module/cursor ids that do not correspond to posts.
    """
    if not html:
        return []
    found: List[str] = []
    seen = set()

    def add(pid: str):
        if pid not in seen:
            seen.add(pid)
            found.append(pid)

    status_hits = 0
    for m in _STATUS_PATH_ID_RE.finditer(html):
        add(m.group(1))
        status_hits += 1
    for m in _CONV_ID_RE.finditer(html):
        add(m.group(1))
    # Only scan generic `rest_id` fields when the page exposed no explicit
    # `/handle/status/<id>` links, because embedded JSON also carries User
    # and Community `rest_id`s that are not tweets.
    if status_hits == 0:
        for m in _REST_ID_RE.finditer(html):
            prefix = html[max(0, m.start() - 120):m.start()]
            if _USER_MARKER_RE.search(prefix):
                continue
            add(m.group(1))

    if min_id:
        floor = int(min_id)
        found = [p for p in found if int(p) > floor]
    found.sort(key=int)
    return found[:limit]
