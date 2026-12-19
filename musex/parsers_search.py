"""Pure parsers for the seven search legs.

Every function in this module is pure: a string or a dict goes in, a list of
`Post` goes out.  No network, no globals, no side effects.  That is what
makes the whole search parsing surface testable against fixtures, and it is
why an upstream markup change shows up as an empty list the caller can
degrade away from instead of an exception that kills the command.

The parsers are deliberately multi-strategy and forgiving.  Each one tries
the shape the upstream is known to emit first and then falls back to looser
shapes, because a search index that redesigns its markup should cost the
leg some fields, not all of its results.  When nothing can be extracted the
parser returns an empty list; it never raises.

Shared conventions:

* Every post id comes from a status/article URL, so the id is always a
  digit string that `Post` accepts.
* The canonical URL is always `https://x.com/<handle>/<status|article>/<id>`
  even when the source was a Nitter mirror, so the rest of the program
  only ever sees one kind of link.
* Engagement numbers are parsed with `util.parse_count` so that a
  "1,234" never silently becomes 0.
"""
from __future__ import annotations

import html as html_mod
import json
import re
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

from . import safety, util
from .model import Post

# ------------------------------------------------------------------ helpers

# Handles that are X route names, not accounts.  A status URL whose first
# path segment is one of these is not a post we can attribute.
RESERVED_HANDLES = frozenset({
    "i", "web", "home", "search", "explore", "notifications", "messages",
    "settings", "login", "signup", "join", "logout", "legal", "about",
    "tos", "privacy", "intent", "hashtag", "hashtags", "compose", "share",
    "account", "accounts", "status", "statuses", "undefined", "null", "none",
})

X_HOSTS = frozenset({
    "x.com", "www.x.com", "mobile.x.com", "m.x.com",
    "twitter.com", "www.twitter.com", "mobile.twitter.com", "m.twitter.com",
})

_SCRIPT_STYLE_RE = re.compile(r"(?is)<(script|style)\b.*?</\1\s*>")
_BR_RE = re.compile(r"(?i)<br\s*/?>")
_P_END_RE = re.compile(r"(?i)</p\s*>")
_TAG_RE = re.compile(r"(?s)<[^>]+>")
_SPACE_RE = re.compile(r"[ \t\r\f\v]+")
_DIV_TAG_RE = re.compile(r"(?i)<div\b[^>]*>|</div\s*>")

_STATUS_PATH_RE = re.compile(r"/([A-Za-z0-9_]{1,15})/(status|article)/(\d{5,25})")


def strip_html(text: str) -> str:
    """Turn an HTML fragment into readable plain text."""
    if not text:
        return ""
    s = _SCRIPT_STYLE_RE.sub(" ", text)
    s = _BR_RE.sub("\n", s)
    s = _P_END_RE.sub("\n", s)
    s = _TAG_RE.sub("", s)
    s = html_mod.unescape(s)
    s = _SPACE_RE.sub(" ", s)
    s = "\n".join(line.strip() for line in s.split("\n"))
    return s.strip()


def _clip(text: str, limit: int) -> str:
    """Trim to a readable length without the diagnostic tail of util.truncate."""
    if not text:
        return ""
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def _class_attr(name: str) -> str:
    """Regex fragment matching a class attribute that contains `name`."""
    return r"class=[\"'][^\"']*\b" + re.escape(name) + r"\b[^\"']*[\"']"


def _div_inner(html: str, open_end: int) -> str:
    """Inner HTML of the <div> whose opening tag ends at `open_end`."""
    depth = 1
    pos = open_end
    while True:
        m = _DIV_TAG_RE.search(html, pos)
        if not m:
            return html[open_end:]
        if m.group(0).lower().startswith("</"):
            depth -= 1
            if depth == 0:
                return html[open_end:m.start()]
        else:
            depth += 1
        pos = m.end()


def status_from_url(url: str, *, allow_mirror: bool = False):
    """Return (handle, id, kind, canonical_url) for an X post URL.

    `kind` is "status" or "article".  Returns None when the URL does not
    point at a post, when the handle is an X route name, or when the host
    is not X.  Mirror hosts (Nitter and friends) are only accepted when
    `allow_mirror` is set; their URLs are rewritten to x.com so a mirror
    link and the original post end up as the same record.
    """
    if not url:
        return None
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return None
    if parts.scheme and parts.scheme not in ("http", "https"):
        return None
    host = (parts.hostname or "").lower()
    if not host:
        return None
    m = _STATUS_PATH_RE.search(parts.path or "")
    if not m:
        return None
    handle, kind, sid = m.group(1), m.group(2), m.group(3)
    if handle.lower() in RESERVED_HANDLES:
        return None
    if host not in X_HOSTS:
        if not (allow_mirror and (host in util.MIRROR_HOSTS or "nitter" in host)):
            return None
    return handle, sid, kind, f"https://x.com/{handle}/{kind}/{sid}"


def _post(handle: str, sid: str, kind: str, text: Optional[str], *,
          created_at: Optional[str] = None, url: Optional[str] = None,
          endpoint: str = "unknown") -> Post:
    """Build one Post from the fields an index leg can supply."""
    post = Post(
        id=sid,
        author=handle,
        text=text or None,
        created_at=created_at or None,
        timestamp=util.parse_timestamp(created_at) if created_at else None,
        url=safety.safe_url(url or f"https://x.com/{handle}/{kind}/{sid}"),
        is_article=(kind == "article"),
    )
    post.mark_all(endpoint)
    return post


# ------------------------------------------------------------------ nitter

_NITTER_ITEM_RE = re.compile(r"class=[\"'][^\"']*\btimeline-item\b", re.I)
_NITTER_USER_RE = re.compile(r'data-username="([^"]+)"', re.I)
_NITTER_LINK_RE = re.compile(r'tweet-link[^>]*href="(/[^"]*?/status/(\d{5,25}))', re.I)
_NITTER_ANY_STATUS_RE = re.compile(r"/status/(\d{5,25})")
_NITTER_DATE_RE = re.compile(r'tweet-date["\'][^>]*>.{0,240}?title="([^"]+)"', re.I | re.S)
_NITTER_CONTENT_RE = re.compile(_class_attr("tweet-content") + r"[^>]*>", re.I)
_NITTER_STATS = (
    ("replies", re.compile(r"icon-comment[^>]*>\s*(?:</span>\s*)?(?:<span[^>]*>)?([^<]{0,24})", re.I)),
    ("reposts", re.compile(r"icon-retweet[^>]*>\s*(?:</span>\s*)?(?:<span[^>]*>)?([^<]{0,24})", re.I)),
    ("likes", re.compile(r"icon-heart[^>]*>\s*(?:</span>\s*)?(?:<span[^>]*>)?([^<]{0,24})", re.I)),
    ("views", re.compile(r"icon-(?:views|eye)[^>]*>\s*(?:</span>\s*)?(?:<span[^>]*>)?([^<]{0,24})", re.I)),
)

# Markers of a bot wall / proof-of-work interstitial.  A Nitter instance
# behind one of these answers HTTP 200 with a challenge page, which must
# never be mistaken for "this query has no results".
BOT_MARKERS = (
    "anubis", "galadriel", "gandalf", "verifying you're not a bot",
    "proof-of-work", "just a moment", "cf-challenge", "checking your browser",
    "attention required! | cloudflare", "enable javascript and cookies",
)


def classify_nitter_page(status: int, text: str) -> str:
    """Classify a Nitter response.

    Returns "ok" (a normal page), "bot-wall", "empty" (the instance says
    there is nothing for this query) or "http-<code>".  Keeping "empty"
    apart from "bot-wall" is the whole point: an empty answer means the
    instance works, a bot wall means it does not.
    """
    if status != 200:
        if status in (401, 403, 429):
            return "bot-wall"
        return f"http-{status}"
    low = (text or "").lower()
    if any(marker in low for marker in BOT_MARKERS):
        return "bot-wall"
    if "no items found" in low:
        return "empty"
    return "ok"


def nitter_cursor(html: str) -> Optional[str]:
    """Extract the pagination cursor from a Nitter search page."""
    if not html:
        return None
    href = None
    m = re.search(r"class=[\"'][^\"']*\bshow-more\b[^\"']*[\"'][^>]*>\s*<a[^>]*href=\"([^\"]+)\"",
                  html, re.I)
    if m:
        href = m.group(1)
    else:
        m = re.search(r"href=\"([^\"]*[?&]cursor=[^\"]*)\"", html, re.I)
        if m:
            href = m.group(1)
    if not href:
        return None
    href = html_mod.unescape(href)
    try:
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(href).query)
    except ValueError:
        return None
    cursor = (params.get("cursor") or [None])[0]
    if cursor and re.fullmatch(r"[A-Za-z0-9_.\-]{1,400}", cursor):
        return cursor
    return None


def _nitter_item(chunk: str, endpoint: str) -> Optional[Post]:
    """One timeline item -> Post, or None when it carries no status id."""
    m_link = _NITTER_LINK_RE.search(chunk)
    sid = m_link.group(2) if m_link else None
    if not sid:
        m_any = _NITTER_ANY_STATUS_RE.search(chunk)
        sid = m_any.group(1) if m_any else None
    if not sid:
        return None

    handle = None
    m_user = _NITTER_USER_RE.search(chunk)
    if m_user:
        handle = safety.safe_handle(m_user.group(1))
    if not handle and m_link:
        m_h = re.match(r"/([A-Za-z0-9_]{1,15})/status/", m_link.group(1))
        if m_h:
            handle = safety.safe_handle(m_h.group(1))
    if not handle:
        return None

    m_date = _NITTER_DATE_RE.search(chunk)
    created = m_date.group(1).strip() if m_date else None

    m_content = _NITTER_CONTENT_RE.search(chunk)
    text = strip_html(_div_inner(chunk, m_content.end())) if m_content else ""

    stats: Dict[str, int] = {}
    for key, rx in _NITTER_STATS:
        m = rx.search(chunk)
        if not m:
            continue
        value = util.parse_count(m.group(1).strip())
        if value is not None:
            stats[key] = value

    post = _post(handle, sid, "status", text, created_at=created, endpoint=endpoint)
    post.likes = stats.get("likes", post.likes)
    post.reposts = stats.get("reposts", post.reposts)
    post.replies = stats.get("replies", post.replies)
    post.views = stats.get("views", post.views)
    post.mark_all(endpoint)
    return post


def _nitter_loose(html: str, endpoint: str) -> List[Post]:
    """Fallback: read every status link of a page whose markup changed."""
    out: List[Post] = []
    seen = set()
    for m in re.finditer(r'href="(/[A-Za-z0-9_]{1,15}/status/(\d{5,25}))', html):
        handle = safety.safe_handle(m.group(1).split("/")[1])
        sid = m.group(2)
        if not handle or sid in seen:
            continue
        seen.add(sid)
        out.append(_post(handle, sid, "status", None, endpoint=endpoint))
    return out


def parse_nitter_search(html: str, endpoint: str = "nitter") -> List[Post]:
    """Parse a Nitter search page into posts.

    Strategy 1 splits the page on `timeline-item` and reads the fields
    Nitter is known to emit (data-username, tweet-link, tweet-date,
    tweet-content, and the counts that follow the engagement icons).
    Strategy 2 runs only when the page still looks like a timeline but
    the field regexes missed, and salvages the bare status links.  An
    empty list means "nothing parseable here", never an exception.
    """
    if not html:
        return []
    out: List[Post] = []
    for chunk in _NITTER_ITEM_RE.split(html)[1:]:
        post = _nitter_item(chunk, endpoint)
        if post is not None:
            out.append(post)
    if not out and "timeline-item" in html:
        out = _nitter_loose(html, endpoint)
    return out


_NITTER_FULLNAME_RE = re.compile(
    r'<a[^>]*' + _class_attr("fullname") + r'[^>]*>(.*?)</a>', re.I | re.S
)
_NITTER_USERNAME_RE = re.compile(
    r'<a[^>]*' + _class_attr("username") + r'[^>]*>(.*?)</a>', re.I | re.S
)


def parse_nitter_users(html: str) -> List[Dict[str, Any]]:
    """Parse a Nitter user search page (`f=users`) into normalised user dicts.

    Nitter user rows carry `data-username`, `.fullname`, `.username`, an
    optional `.verified-icon` badge, and `.tweet-content` for the bio.
    Follower counts are not present on the search card, so they stay None.
    """
    if not html:
        return []
    out: List[Dict[str, Any]] = []
    seen = set()
    for chunk in _NITTER_ITEM_RE.split(html)[1:]:
        handle = None
        m_user = _NITTER_USER_RE.search(chunk)
        if m_user:
            handle = safety.safe_handle(m_user.group(1))
        if not handle:
            m_uname = _NITTER_USERNAME_RE.search(chunk)
            if m_uname:
                handle = safety.safe_handle(strip_html(m_uname.group(1)))
        if not handle:
            continue
        low = handle.lower()
        if low in RESERVED_HANDLES or low in seen:
            continue
        seen.add(low)

        m_full = _NITTER_FULLNAME_RE.search(chunk)
        name = strip_html(m_full.group(1)) if m_full else handle
        m_bio = _NITTER_CONTENT_RE.search(chunk)
        bio = strip_html(_div_inner(chunk, m_bio.end())) if m_bio else ""
        verified = "verified-icon" in chunk

        out.append({
            "screen_name": handle,
            "name": name or handle,
            "description": util.truncate(bio, 400) if bio else "",
            "followers": None,
            "following": None,
            "verified": verified,
            "url": safety.safe_url(f"https://x.com/{handle}"),
        })
    return out


# ------------------------------------------------------------------ ddg

_DDG_SNIPPET_RE = re.compile(
    _class_attr("result__snippet") + r"[^>]*>(.*?)(?:</a>|</div>)", re.I | re.S)


def _decode_ddg_href(href: str) -> str:
    """Undo DuckDuckGo's /l/?uddg=<encoded> redirect wrapper."""
    href = html_mod.unescape(href or "")
    if href.startswith("//"):
        href = "https:" + href
    m = re.search(r"[?&]uddg=([^&]+)", href)
    if m:
        try:
            return urllib.parse.unquote(m.group(1))
        except (ValueError, UnicodeDecodeError):
            return href
    return href


def parse_ddg_html(html: str, endpoint: str = "ddg") -> List[Post]:
    """Parse a DuckDuckGo html result page into posts.

    Both status pages and article pages are collected; an article page
    (`x.com/<handle>/article/<id>`) becomes one post whose id is the
    article id.  Profile pages, hashtags and everything else are dropped.
    """
    if not html:
        return []
    anchors: List[Tuple[str, str]] = []
    for m in re.finditer(r"(?is)<a\b([^>]*)>(.*?)</a>", html):
        attrs, inner = m.group(1), m.group(2)
        if "result__a" not in attrs:
            continue
        href_m = re.search(r'href="([^"]*)"', attrs)
        if not href_m:
            continue
        anchors.append((html_mod.unescape(href_m.group(1)),
                        strip_html(html_mod.unescape(inner))))
    if not anchors:
        return []
    snippets = [strip_html(html_mod.unescape(s)) for s in _DDG_SNIPPET_RE.findall(html)]
    out: List[Post] = []
    for i, (href, title) in enumerate(anchors):
        info = status_from_url(_decode_ddg_href(href))
        if not info:
            continue
        handle, sid, kind, canonical = info
        snippet = snippets[i] if i < len(snippets) else ""
        text = title
        if snippet and snippet not in text:
            text = f"{title} — {snippet}" if title else snippet
        out.append(_post(handle, sid, kind, _clip(text, 400), url=canonical, endpoint=endpoint))
    return out


# -------------------------------------------------------------- startpage

_SP_DESCRIPTION_RE = re.compile(
    _class_attr("description") + r"[^>]*>(.*?)</p>", re.I | re.S)
_SP_HREF_RE = re.compile(r'href="(https?://[^"]+)"', re.I)


def _description_after(html: str, pos: int, window: int = 3000) -> str:
    """First result description that follows `pos`."""
    m = _SP_DESCRIPTION_RE.search(html[pos:pos + window])
    return strip_html(html_mod.unescape(m.group(1))) if m else ""


def parse_startpage_html(html: str, endpoint: str = "startpage") -> List[Post]:
    """Parse a Startpage result page into posts.

    Each result carries several anchors to the same URL plus a
    `<h2 class="wgl-title">` title and a `<p class="description">` body.
    A title anchor may point at a redirector instead of the post, so
    orphan titles are paired with the next uncovered direct x.com link in
    document order.
    """
    if not html:
        return []
    clean = _SCRIPT_STYLE_RE.sub(" ", html)

    titled: Dict[str, Tuple[str, str]] = {}
    orphans: List[Tuple[int, str, str]] = []
    for m in re.finditer(r"(?is)<h2\b([^>]*)>(.*?)</h2>", clean):
        attrs, inner = m.group(1), m.group(2)
        if "wgl-title" not in attrs:
            continue
        title = strip_html(html_mod.unescape(inner))
        # The title anchor usually wraps the h2; some builds put it
        # inside.  Accept both before giving up on the title.
        href = ""
        inner_anchor = re.search(r"(?is)<a\b([^>]*)>", inner)
        if inner_anchor:
            href_m = re.search(r'href="([^"]*)"', inner_anchor.group(1))
            href = html_mod.unescape(href_m.group(1)) if href_m else ""
        if not href:
            head = clean[max(0, m.start() - 600):m.start()]
            anchor = None
            for am in re.finditer(r"(?is)<a\b([^>]*)>", head):
                anchor = am
            if anchor is not None:
                href_m = re.search(r'href="([^"]*)"', anchor.group(1))
                href = html_mod.unescape(href_m.group(1)) if href_m else ""
        snippet = _description_after(clean, m.end())
        info = status_from_url(href)
        if info:
            titled.setdefault(info[1], (title, snippet))
        else:
            orphans.append((m.start(), title, snippet))

    out: List[Post] = []
    seen = set()
    for m in _SP_HREF_RE.finditer(clean):
        href = html_mod.unescape(m.group(1))
        info = status_from_url(href)
        if not info:
            continue
        handle, sid, kind, canonical = info
        if sid in seen:
            continue
        seen.add(sid)
        title, snippet = titled.get(sid, ("", ""))
        if not title and not snippet and orphans and orphans[0][0] < m.start():
            _, title, snippet = orphans.pop(0)
        text = snippet or title
        if title and snippet and title[:40] not in snippet:
            text = f"{title} — {snippet}"
        out.append(_post(handle, sid, kind, _clip(text, 400), url=canonical, endpoint=endpoint))
    return out


def startpage_next_fields(html: str) -> Optional[List[Tuple[str, str]]]:
    """Hidden fields of the Next-page form, with `page` forced to 2.

    Returns None when the page carries no such form, which tells the
    caller that there is no second page to replay.
    """
    if not html:
        return None
    for form in re.findall(r"(?is)<form[^>]*>(.*?)</form>", html):
        fields: List[Tuple[str, str]] = []
        has_page = False
        for tag in re.findall(r"(?is)<input[^>]*>", form):
            name_m = re.search(r'name="([^"]+)"', tag)
            if not name_m:
                continue
            value_m = re.search(r'value="([^"]*)"', tag)
            name = name_m.group(1)
            fields.append((name, html_mod.unescape(value_m.group(1)) if value_m else ""))
            if name == "page":
                has_page = True
        if has_page:
            return [(k, "2" if k == "page" else v) for k, v in fields]
    return None


# ---------------------------------------------------------------- searxng

def parse_searxng(payload: Any, endpoint: str = "searxng") -> List[Post]:
    """Parse a SearXNG JSON payload into posts.

    Only `results[]` rows whose url is an x.com/twitter.com status page
    become posts.  The body is taken from `content` and falls back to
    `title`.
    """
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return []
    if not isinstance(payload, dict):
        return []
    rows = payload.get("results")
    if not isinstance(rows, list):
        return []
    out: List[Post] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = row.get("url")
        if not isinstance(url, str):
            continue
        info = status_from_url(url)
        if not info:
            continue
        handle, sid, kind, canonical = info
        text = strip_html(row.get("content") or row.get("title") or "")
        created = row.get("publishedDate") or row.get("published_date") or ""
        out.append(_post(handle, sid, kind, _clip(text, 400), created_at=created or None,
                         url=canonical, endpoint=endpoint))
    return out


# ----------------------------------------------------------------- tavily

def parse_tavily(payload: Any, endpoint: str = "tavily") -> List[Post]:
    """Parse a Tavily search payload into posts.

    Tavily is asked for `include_domains: ["x.com"]`, so a result url is
    normally an x.com status or article page; anything else is dropped.
    """
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return []
    if not isinstance(payload, dict):
        return []
    rows = payload.get("results")
    if not isinstance(rows, list):
        return []
    out: List[Post] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = row.get("url")
        if not isinstance(url, str):
            continue
        info = status_from_url(url)
        if not info:
            continue
        handle, sid, kind, canonical = info
        title = strip_html(row.get("title") or "")
        content = strip_html(row.get("content") or "")
        text = title
        if content and content not in text:
            text = f"{title} — {content}" if title else content
        created = row.get("published_date") or ""
        out.append(_post(handle, sid, kind, _clip(text, 400), created_at=created or None,
                         url=canonical, endpoint=endpoint))
    return out


# -------------------------------------------------------------------- you

def parse_you(payload: Any, endpoint: str = "you") -> List[Post]:
    """Parse a You.com search payload into posts.

    Accepts the inner `{"results": {"web": [...]}}` object and also the
    MCP envelope `{"result": {"content": [{"type": "text", ...}]}}`, whose
    text is itself a JSON document.  Both shapes appear in the wild.
    """
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return []
    if not isinstance(payload, dict):
        return []
    if "result" in payload and "results" not in payload:
        text = ""
        content = (payload.get("result") or {}).get("content") or []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                text += part.get("text") or ""
        if not text:
            return []
        try:
            payload = json.loads(text)
        except ValueError:
            return []
        if not isinstance(payload, dict):
            return []
    results = payload.get("results")
    web = results.get("web") if isinstance(results, dict) else None
    if not isinstance(web, list):
        return []
    out: List[Post] = []
    for row in web:
        if not isinstance(row, dict):
            continue
        url = row.get("url")
        if not isinstance(url, str):
            continue
        info = status_from_url(url)
        if not info:
            continue
        handle, sid, kind, canonical = info
        title = strip_html(row.get("title") or "")
        snippets = row.get("snippets")
        if isinstance(snippets, list):
            snippet = " ".join(str(s) for s in snippets)
        else:
            snippet = str(snippets or "")
        snippet = strip_html(snippet) or strip_html(row.get("description") or "")
        text = title
        if snippet and snippet not in text:
            text = f"{title} — {snippet}" if title else snippet
        created = row.get("page_age") or row.get("publishedDate") or ""
        out.append(_post(handle, sid, kind, _clip(text, 400), created_at=created or None,
                         url=canonical, endpoint=endpoint))
    return out


# -------------------------------------------------------------------- exa

_EXA_SPLIT_RE = re.compile(r"\n(?=Title: )")


def parse_exa_text(text: str, endpoint: str = "exa") -> List[Post]:
    """Parse the text of an Exa `web_search_exa` tool result into posts.

    The tool returns one block per hit: `Title:` / `URL:` / `Published:` /
    `Highlights:`.  Exa's index carries no x.com pages of its own, it
    carries Nitter mirror pages, so a mirror status link is mapped back
    to the canonical x.com URL here.
    """
    if not text:
        return []
    out: List[Post] = []
    for entry in _EXA_SPLIT_RE.split(text):
        m_url = re.search(r"(?im)^URL:\s*(\S+)", entry)
        if not m_url:
            continue
        info = status_from_url(html_mod.unescape(m_url.group(1)), allow_mirror=True)
        if not info:
            continue
        handle, sid, kind, canonical = info
        m_pub = re.search(r"(?im)^Published:\s*(.+)$", entry)
        created = m_pub.group(1).strip() if m_pub else None
        m_hl = re.search(r"(?is)^Highlights:\s*(.*)$", entry, re.M)
        highlight = ""
        if m_hl:
            highlight = m_hl.group(1).strip()
            if highlight.startswith("["):
                try:
                    items = json.loads(highlight)
                except ValueError:
                    items = None
                if isinstance(items, list):
                    highlight = " ".join(str(i) for i in items)
            highlight = re.sub(r"\s+", " ", highlight).strip(" \"'[]")
        out.append(_post(handle, sid, kind, _clip(highlight, 400), created_at=created,
                         url=canonical, endpoint=endpoint))
    return out


# ------------------------------------------------------------------- mcp

def parse_sse_lines(body: str) -> List[dict]:
    """Parse the `data:` lines of an SSE stream into JSON objects."""
    out: List[dict] = []
    for line in (body or "").splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        chunk = line[5:].strip()
        if not chunk or chunk == "[DONE]":
            continue
        try:
            obj = json.loads(chunk)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def mcp_text(body: str) -> str:
    """Extract the tool-result text of an MCP response.

    Accepts both the SSE framing and a plain JSON body, and returns an
    empty string when the body carries no text content.
    """
    objects = parse_sse_lines(body)
    if not objects:
        try:
            obj = json.loads(body)
        except (ValueError, TypeError):
            return ""
        objects = [obj] if isinstance(obj, dict) else []
    for obj in objects:
        if "error" in obj:
            return ""
        content = (obj.get("result") or {}).get("content") or []
        texts = [c.get("text", "") for c in content
                 if isinstance(c, dict) and c.get("type") == "text"]
        if texts:
            return "\n".join(texts)
    return ""


# --------------------------------------------------------- query helpers

_OPERATOR_RE = re.compile(r"^[a-z_]+:", re.I)
_CJK_RE = re.compile(r"[\u3040-\u30ff\uac00-\ud7af\u4e00-\u9fff]")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_ES_WORDS = frozenset({
    "gratis", "gratuito", "gratuita", "nodos", "nodo", "como", "cómo",
    "para", "sin", "los", "las", "una", "del", "por", "qué", "que",
    "descargar", "precio", "noticias", "sobre",
})


def detect_lang(query: str) -> str:
    """Coarse query-language detection for search routing.

    Returns one of ja / ko / zh / es / en.  Kana wins over Han because a
    Japanese query usually contains both; Han alone is Chinese.
    """
    text = query or ""
    if re.search(r"[\u3040-\u30ff]", text):
        return "ja"
    if re.search(r"[\uac00-\ud7af]", text):
        return "ko"
    if re.search(r"[\u4e00-\u9fff]", text):
        return "zh"
    words = set(re.findall(r"[a-záéíóúñü]+", text.lower()))
    if words & _ES_WORDS or re.search(r"[ñ¿¡]", text):
        return "es"
    return "en"


def decompose_terms(query: str) -> List[str]:
    """Split a query into searchable terms, most distinctive first.

    Operator terms (`lang:`, `since:`, `from:`) are dropped: X's guest
    index answers those with nothing at all.  CJK and longer terms sort
    first because they carry more of the query's meaning.
    """
    terms = [t for t in re.split(r"\s+", (query or "").strip()) if t]
    kept: List[str] = []
    seen = set()
    for term in terms:
        if _OPERATOR_RE.match(term):
            continue
        key = term.lower()
        if key in seen:
            continue
        seen.add(key)
        kept.append(term)

    def rank(term: str):
        return (1 if _CJK_RE.search(term) else 0, len(term))

    return sorted(kept, key=rank, reverse=True)


def term_coverage(text: str, terms: List[str]) -> float:
    """Fraction of the query terms that occur in the text (0.0 - 1.0).

    A post that contains every term is a full match; the Nitter leg uses
    this to rank a decomposed result set.
    """
    wanted = [t for t in (terms or []) if t]
    if not wanted:
        return 0.0
    low = (text or "").lower()
    hits = sum(1 for term in wanted if term.lower() in low)
    return hits / len(wanted)


def _bigrams(match) -> str:
    """Replacement for re.sub: split a CJK run into space separated bigrams."""
    run = match.group(0)
    if len(run) < 4:
        return run
    return " ".join(run[i:i + 2] for i in range(0, len(run) - 1, 2))


def zh_query_variants(query: str) -> List[str]:
    """Extra query shapes that raise Chinese recall.

    A quoted phrase form and a bigram-spaced form are the two shapes
    that measurably return status pages a plain CJK query misses.
    """
    out: List[str] = []
    text = (query or "").strip()
    if re.fullmatch(r"[\u4e00-\u9fff]{2,}", text):
        out.append(f'"{text}"')
    spaced = _CJK_RUN_RE.sub(_bigrams, text)
    if spaced != text:
        out.append(spaced)
    return out
