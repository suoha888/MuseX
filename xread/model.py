"""The unified Post record and field-level merging.

Every endpoint adapter returns `Post` objects.  Merging happens here and only
here, so two endpoints that each know part of a post produce one record with
per-field provenance instead of one endpoint's partial view winning outright.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from . import safety, util

NUMERIC_FIELDS = ("likes", "reposts", "replies", "views", "bookmarks")
SCALAR_FIELDS = (
    "author", "author_name", "reposted_by", "created_at", "timestamp",
    "url", "parent_id", "quoted_id", "article_title", "lang", "is_reply",
)
BOOL_FIELDS = ("is_note", "is_article")


@dataclass
class Post:
    """One post, possibly assembled from several endpoints."""

    id: str
    author: Optional[str] = None
    author_name: Optional[str] = None
    reposted_by: Optional[str] = None
    text: Optional[str] = None
    created_at: Optional[str] = None
    timestamp: Optional[int] = None
    url: Optional[str] = None
    parent_id: Optional[str] = None
    quoted_id: Optional[str] = None
    likes: Optional[int] = None
    reposts: Optional[int] = None
    replies: Optional[int] = None
    views: Optional[int] = None
    bookmarks: Optional[int] = None
    is_note: bool = False
    is_article: bool = False
    article_title: Optional[str] = None
    article_blocks: Optional[List[dict]] = None
    media: List[dict] = field(default_factory=list)
    # field name -> endpoint that supplied it
    sources: Dict[str, str] = field(default_factory=dict)
    lang: Optional[str] = None
    is_reply: Optional[bool] = None

    # ------------------------------------------------------------- construction
    def __post_init__(self):
        self.id = str(self.id)
        self.author = safety.safe_handle(self.author)
        self.reposted_by = safety.safe_handle(self.reposted_by)
        self.parent_id = safety.safe_id(self.parent_id)
        self.lang = safety.safe_lang(self.lang)
        self.is_reply = True if self.parent_id else (self.is_reply if type(self.is_reply) is bool else None)
        self.quoted_id = safety.safe_id(self.quoted_id)
        for name in NUMERIC_FIELDS:
            setattr(self, name, util.parse_count(getattr(self, name)))
        self.timestamp = util.parse_timestamp(self.timestamp)
        if self.timestamp and not self.created_at:
            self.created_at = util.iso_from_ts(self.timestamp)
        if not self.url and self.author:
            self.url = util.status_url(self.author, self.id)

    def set_source(self, name: str, endpoint: str):
        """Record which endpoint produced field `name`."""
        self.sources[name] = endpoint

    def mark_all(self, endpoint: str):
        for name in ("text", "author", "created_at", "parent_id", "quoted_id",
                     "article_title", "article_blocks", "media", "lang", "is_reply", "timestamp", *NUMERIC_FIELDS):
            if getattr(self, name, None) not in (None, "", [], {}):
                self.sources.setdefault(name, endpoint)
        return self

    # ------------------------------------------------------------------ merge
    def merge(self, other: "Post", endpoint: Optional[str] = None) -> "Post":
        """Field-wise union with `other`.  Never loses a field that either side has.

        Rules:
        * text      -> the longer one wins (truncation is the common defect)
        * numerics  -> the larger one wins (missing stats read as 0 upstream)
        * scalars   -> the existing value wins; `other` fills gaps
        * media     -> union by url
        * flags     -> logical or
        """
        if other is None or other.id != self.id:
            return self
        src = endpoint or other.sources.get("text") or "unknown"

        if other.text and (not self.text or len(other.text) > len(self.text)):
            self.text, self.sources["text"] = other.text, other.sources.get("text", src)

        for name in SCALAR_FIELDS:
            if getattr(self, name) in (None, "") and getattr(other, name) not in (None, ""):
                setattr(self, name, getattr(other, name))
                self.sources[name] = other.sources.get(name, src)

        if other.is_reply is True:
            self.is_reply = True
            self.sources["is_reply"] = other.sources.get("is_reply", src)
        for name in NUMERIC_FIELDS:
            mine, theirs = getattr(self, name), getattr(other, name)
            if theirs is not None and (mine is None or theirs > mine):
                setattr(self, name, theirs)
                self.sources[name] = other.sources.get(name, src)

        for name in BOOL_FIELDS:
            if getattr(other, name) and not getattr(self, name):
                setattr(self, name, True)
                self.sources[name] = other.sources.get(name, src)

        if other.article_blocks and not self.article_blocks:
            self.article_blocks = other.article_blocks
            self.sources["article_blocks"] = other.sources.get("article_blocks", src)

        if other.media:
            known = {m.get("url") for m in self.media if isinstance(m, dict)}
            for m in other.media:
                if isinstance(m, dict) and m.get("url") not in known:
                    self.media.append(m)
                    known.add(m.get("url"))
            self.sources.setdefault("media", other.sources.get("media", src))
        return self

    def completeness(self) -> float:
        """Rough 0-1 score of how much of the record is populated.

        Used to prefer a merged record over a single-source one when two
        candidates describe the same post.
        """
        wanted = ("text", "author", "timestamp", "likes", "reposts", "replies", "views")
        have = sum(1 for k in wanted if getattr(self, k) not in (None, ""))
        bonus = 0.5 if self.article_blocks else 0.0
        return min(1.0, (have / len(wanted)) + bonus)

    # ------------------------------------------------------------------ output
    def to_dict(self, include_sources: bool = True) -> Dict[str, Any]:
        out: Dict[str, Any] = {"id": self.id}
        for name in ("author", "author_name", "reposted_by", "url", "created_at", "timestamp",
                     "parent_id", "quoted_id", "text", "article_title", "lang", "is_reply"):
            v = getattr(self, name)
            if v not in (None, ""):
                out[name] = v
        for name in NUMERIC_FIELDS:
            v = getattr(self, name)
            if v is not None:
                out[name] = v
        for name in BOOL_FIELDS:
            if getattr(self, name):
                out[name] = True
        if self.article_blocks:
            out["article_blocks"] = self.article_blocks
        if self.media:
            out["media"] = self.media
        if include_sources and self.sources:
            out["sources"] = self.sources
        return out

    def engagement(self) -> int:
        return sum(getattr(self, k) or 0 for k in ("likes", "reposts", "replies"))

    def summary_line(self, full: bool = False) -> str:
        head = f"@{self.author or '?'}"
        bits = []
        for k in ("likes", "reposts", "replies", "views"):
            v = getattr(self, k)
            if v is not None:
                bits.append(f"{k}={v}")
        if self.created_at:
            bits.append(self.created_at[:16])
        tail = ("  [" + ", ".join(bits) + "]") if bits else ""
        text = (self.text or "").strip().replace("\n", " ")
        if not full:
            text = text[:220]
        return f"{head} ({self.id}){tail}\n    {text}"


def merge_posts(posts: List[Post]) -> List[Post]:
    """Collapse a list of posts by id, merging fields across duplicates.

    Order of first appearance is preserved, so caller-controlled ranking is
    not disturbed by the merge.
    """
    by_id: Dict[str, Post] = {}
    order: List[str] = []
    for p in posts:
        if p is None or not p.id:
            continue
        if p.id in by_id:
            by_id[p.id].merge(p)
        else:
            by_id[p.id] = p
            order.append(p.id)
    return [by_id[i] for i in order]
